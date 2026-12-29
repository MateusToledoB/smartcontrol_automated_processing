from contextlib import suppress
from datetime import timedelta
import re

from selenium.common.exceptions import (
    ElementClickInterceptedException, NoSuchElementException,
    StaleElementReferenceException, TimeoutException, WebDriverException,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import Select, WebDriverWait

from infrastructure.smartsheet.smartsheet_client import SmartsheetClient
from services.treatment_rules import TreatmentRules
from utils.pesquisa_temporarios import (
    PontoFechado, abrir_editor_pe, aguardar_livre, clicar, selecionar_data_jornada,
)
from utils.resultado_apontamento import conferir_batidas, notificacoes_visiveis
from utils.selenium_utils import SeleniumUtils


FASE_ABERTURA = "abrir o editor de ponto"
TIMEOUT_ABERTURA = f"Tempo esgotado ao {FASE_ABERTURA} (TimeoutException). Nenhum salvamento iniciado."


def _resultado(status, motivo=""):
    return [{"column": "Status", "value": status},
            {"column": "Motivo Recusa", "value": motivo}]


def _recusa(motivo):
    return _resultado("Não Tratado", motivo)


class FaltaAbono:
    def __init__(self, driver, row_id, sheet_id, token, data_registro, classificacao_falta_lancado, cr_number, df_cr, observacao, gerente_regional):
        self.driver = driver
        self.row_id = row_id
        self.sheet_id = sheet_id
        self.token = token
        self.data_registro = data_registro
        self.classificacao_falta_lancado = classificacao_falta_lancado
        self.cr_number = cr_number
        self.df_cr = df_cr
        self.observacao = observacao
        self.gerente_regional = gerente_regional

    dict_classificacao_fata = {
        "abandono": "Abandono",
        "atraso": "Atrasos",
        "falta": "Falta",
        "suspensão": "Suspensão",
        "integração cliente": "Integração Cliente",
        "reciclagem": "Treinamento / Reciclagem",
        "liberado pelo cliente": "Hora Justificada Empresa",
        "capacitação teórica": "Capacitação Teórica"
    }

    @staticmethod
    def _ler_duracao_falta(texto):
        """Lê duração HH:MM, inclusive com sinal e mais de 23 horas."""
        texto = str(texto).strip().replace("\u2212", "-").replace("\u2013", "-")
        partes = re.fullmatch(r"([+-]?)(\d+):([0-5]\d)", texto)
        if not partes:
            raise ValueError(f"Tempo de falta inválido: {texto!r}")
        sinal, horas, minutos = partes.groups()
        duracao = timedelta(hours=int(horas), minutes=int(minutos))
        return -duracao if sinal == "-" else duracao

    JUSTIFICATIVAS_ACEITAS = {
        "Acompanhamento de Menores", "Atestado Médico", "Atestado Odontológico",
        "Licença Paternidade", "Licença Casamento", "Licença Óbito", "Atestado",
        "Calamidade", "Certidão Eleitoral", "Compensada com HE", "Doação de Sangue",
        "Eleição - Votação", "Licença", "Serviço Militar/Alistamento",
    }
    GERENTES_COM_INTERVALO = {
        "AYRTON BRUNO DA CRUZ RIBEIRO", "JEFFERSON GUSTAVO DA SILVA", "WILLIAN ROBERTO DE OLIVEIRA",
    }
    RADIO_DISPENSA = ("//input[@type='radio' and "
                      "normalize-space(following-sibling::text()[1])='Dispensa / suspensão']")
    SALVAR = "//*[@id='motivo_abonar']/following::*[@title='Salvar'][1]"
    FECHADO = "//span[@title='Fechado']//img[@src='/smartgps/images/bt_travar_d.png']"
    FRAME_JORNADA = '//*[@id="v-app-div"]/div[1]/div/div/div[2]/div/iframe'

    def _ponto_fechado(self):
        return any(e.is_displayed() for e in self.driver.find_elements(By.XPATH, self.FECHADO))

    def _contar_batidas(self, espera):
        espera.until(EC.presence_of_element_located((By.ID, "marcacoes_jornada_div")))
        return len(self.driver.find_elements(
            By.XPATH, '//*[@id="marcacoes_jornada_div"]//td[normalize-space()="Incluído"]'
            '/ancestor::tr/following-sibling::tr'
            '[following-sibling::tr/td[normalize-space()="Carga horária :"]]'))

    def _acessar_jornada_para_conferencia(self, espera):
        def editor_visivel():
            return any(e.is_displayed() for e in self.driver.find_elements(By.ID, "data_jornada"))

        # O clique pode ter funcionado antes de a espera pelo portal expirar.
        if editor_visivel():
            return
        for frame in self.driver.find_elements(By.XPATH, self.FRAME_JORNADA):
            if frame.is_displayed():
                self.driver.switch_to.frame(frame)
                if editor_visivel():
                    return
                self.driver.switch_to.default_content()

        abrir_editor_pe(self.driver, timeout=5, aceitar_link=True)
        espera.until(EC.frame_to_be_available_and_switch_to_it((By.XPATH, self.FRAME_JORNADA)))

    def conferir_timeout_abertura(self):
        """Confere a jornada sem lançar abono. Sem confirmação, preserva a recusa."""
        try:
            self.driver.switch_to.default_content()
            if self._ponto_fechado():
                return []
            espera = WebDriverWait(self.driver, 10)
            self._acessar_jornada_para_conferencia(espera)
            selecionar_data_jornada(self.driver, self.data_registro)
            if self._ponto_fechado():
                return []
            total = self._contar_batidas(espera)
            if not total or total % 2:
                return []
            if conferir_batidas(self.driver, total, self.data_registro) is None:
                return _resultado("Tratado")
        except (WebDriverException, ValueError) as exc:
            print(f"[abono] Linha {self.row_id} | Conferência após timeout: {type(exc).__name__}", flush=True)
        finally:
            with suppress(WebDriverException):
                self.driver.switch_to.default_content()
        return []

    def _registrada(self, motivo):
        # As opções vêm exclusivamente da tabela de classificações do robô.
        return any(e.is_displayed() for e in self.driver.find_elements(
            By.XPATH, f"//td[normalize-space(text())='{motivo}']"))

    def _confirmar_abono(self, motivo, anteriores):
        def confirmado(driver):
            if self._registrada(motivo):
                return True
            novas = notificacoes_visiveis(driver) - anteriores
            textos = {texto for _, texto in novas}
            return textos in ({"Registro realizado com sucesso"}, {"Registros salvos com sucesso"})

        WebDriverWait(self.driver, 20, ignored_exceptions=(StaleElementReferenceException,)).until(
            confirmado, "O portal não confirmou a justificativa.")
        aguardar_livre(self.driver)

    def _falha(self, fase, erro, salvamento_iniciado):
        tipo = type(erro).__name__
        print(f"[abono] Linha {self.row_id} | Etapa: {fase} | {tipo} | "
              f"Salvamento iniciado: {salvamento_iniciado}", flush=True)
        if not salvamento_iniciado:
            try:
                if self._ponto_fechado():
                    return _recusa("ponto fechado")
            except Exception:
                # Uma sessão encerrada também impede a consulta ao cadeado.
                pass
            if fase == FASE_ABERTURA and isinstance(erro, TimeoutException):
                return self.conferir_timeout_abertura() or _recusa(TIMEOUT_ABERTURA)
        if isinstance(erro, TimeoutException):
            detalhe = "Tempo esgotado"
        elif isinstance(erro, ElementClickInterceptedException):
            detalhe = "Clique bloqueado no portal"
        elif isinstance(erro, NoSuchElementException):
            detalhe = "Campo ou opção não encontrado no portal"
        elif isinstance(erro, StaleElementReferenceException):
            detalhe = "A tela mudou durante a operação"
        elif isinstance(erro, ValueError) and fase == "ler o tempo de falta":
            detalhe = "Duração inválida, esperado HH:MM"
        else:
            detalhe = "Falha"
        aviso = ("Conferir o ponto antes de repetir." if salvamento_iniciado
                 else "Nenhum salvamento iniciado.")
        return _recusa(f"{detalhe} ao {fase} ({tipo}). {aviso}")

    def adjust(self):
        fase = "validar a classificação da falta"
        salvamento_iniciado = False
        try:
            chave = str(self.classificacao_falta_lancado or "").strip().casefold()
            classificacao = self.dict_classificacao_fata.get(chave)
            if not classificacao:
                return _recusa("Classificação da falta ausente ou não reconhecida.")

            fase = FASE_ABERTURA
            abrir_editor_pe(self.driver)
            aguardar_livre(self.driver)
            fase = "acessar o formulário da jornada"
            espera = WebDriverWait(self.driver, 20)
            espera.until(EC.frame_to_be_available_and_switch_to_it((By.XPATH, self.FRAME_JORNADA)))
            fase = "selecionar a data da jornada"
            selecionar_data_jornada(self.driver, self.data_registro)

            fase = "conferir a justificativa existente"
            lancamento = SeleniumUtils.verifica_lancamento(self.driver)
            if not lancamento and self._registrada(classificacao):
                lancamento = classificacao
            if lancamento:
                if lancamento == classificacao or lancamento in self.JUSTIFICATIVAS_ACEITAS:
                    return _resultado("Tratado", lancamento)
                return _recusa("Lançamento Justificativa divergente")

            fase = "ler o horário contratual"
            horario = espera.until(EC.presence_of_element_located((By.XPATH, '//*[@selected="selected"]')))
            if horario.get_attribute("innerText").strip() == "FOLGA":
                return _recusa("Dia de folga")

            fase = "ler o tempo de falta"
            falta = espera.until(EC.presence_of_element_located((By.XPATH, "//font[@color='red']")))
            duracao = falta.text.strip()
            if not duracao:
                return _recusa("Sem tempo de falta gerado")
            observar = abs(self._ler_duracao_falta(duracao)) > timedelta(hours=3)

            fase = "contar as batidas da jornada"
            total = self._contar_batidas(espera)
            liberado = classificacao == "Hora Justificada Empresa"
            if liberado and total > 4:
                return _recusa("Mais de 4 batidas")
            if total > 5:
                return _recusa("Excesso de batidas")
            if total % 2:
                return _recusa("Batida impar" if liberado and total == 1 else "Batida impar.")
            if total and classificacao == "Integração Cliente":
                return _recusa("Batida realizada em integração")
            if total and classificacao == "Capacitação Teórica":
                return _recusa("Batida realizada em dia de curso")

            motivo = classificacao
            if liberado and total in (0, 2):
                fase = "validar a autorização do CR"
                if not self.cr_number or not str(self.cr_number).isdigit():
                    return _recusa("CR ausente ou inválido.")
                tipo = "dia" if total == 0 else "hora"
                if SmartsheetClient.return_validation_cr(self.df_cr, self.cr_number, tipo) == "NÃO":
                    return _recusa("CR não autorizado")
                if total == 0:
                    motivo = "Dia Justificado Empresa"

            if classificacao in {"Suspensão", "Falta", "Atrasos", "Abandono"}:
                fase = "selecionar Dispensa / suspensão"
                clicar(self.driver, self.RADIO_DISPENSA)
                aguardar_livre(self.driver)

            fase = f"selecionar a justificativa {motivo}"
            espera.until(EC.presence_of_element_located((
                By.XPATH, f"//*[@id='motivo_abonar']/option[normalize-space(.)='{motivo}']")))
            campo = espera.until(EC.element_to_be_clickable((By.ID, "motivo_abonar")))
            Select(campo).select_by_visible_text(motivo)
            aguardar_livre(self.driver)
            campo = espera.until(EC.element_to_be_clickable((By.ID, "motivo_abonar")))
            if Select(campo).first_selected_option.text.strip() != motivo:
                return _recusa(f"O portal não manteve a justificativa {motivo}. Nenhum salvamento iniciado.")

            fase = "localizar o botão Salvar da justificativa"
            salvar = espera.until(EC.element_to_be_clickable((By.XPATH, self.SALVAR)))
            self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", salvar)
            anteriores = notificacoes_visiveis(self.driver)
            fase = "salvar a justificativa"
            salvamento_iniciado = True
            salvar.click()  # Nunca repetir o clique em caso de falha de confirmação.
            fase = "confirmar a justificativa no portal"
            self._confirmar_abono(motivo, anteriores)

            if (liberado and total == 2
                    and str(self.gerente_regional or "").strip().upper() in self.GERENTES_COM_INTERVALO):
                fase = "lançar o intervalo após o abono"
                if TreatmentRules.check_interval_launch(self.driver, self.data_registro) is False:
                    return _recusa("Erro ao lançar intervalo para ch > 6h. Conferir o ponto antes de repetir.")

            if observar:
                fase = "registrar a observação da falta acima de 3h"
                updates = []
                retorno = TreatmentRules.records_observation(
                    self.driver, self.observacao, self.data_registro, updates)
                if retorno or updates:
                    return _recusa("Abono confirmado, mas a observação da falta acima de 3h não foi confirmada. "
                                   "Conferir o ponto antes de repetir.")
            return _resultado("Tratado")
        except PontoFechado:
            return _recusa("ponto fechado")
        except Exception as exc:
            return self._falha(fase, exc, salvamento_iniciado)






from datetime import datetime, timedelta
import re

from core.settings import settings
from orchestrators.processamento import (
    argumentos, conectar, normalizar_resultado, processar_lote, recusa, tem_recusa_anterior,
)
from services.temporarios.problema_no_equipamento.horario_contratual_previsto_temp import HorarioContratualPrevistoTemp
from services.temporarios.problema_no_equipamento.informar_horario_realizado_temp import InformarHorarioRealizadoTemp
from services.temporarios.problema_no_equipamento.falta_abono_temp import FaltaAbonoTemp
from services.temporarios.apontamento_impar.apontamento_impar_temp import ApontamentoImparTemp
from services.temporarios.problema_no_equipamento.falta_com_desconto_bh_temp import FaltaDescontoBHTemp
from utils.resultado_apontamento import normalizar_resultado_apontamento
from utils.selenium_utils import SeleniumUtils
from utils.pesquisa_temporarios import (
    ColaboradorNaoEncontrado, pesquisar_temporario, aguardar_livre,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait


def preparar_dados(dados):
    colaborador = str(dados.get('Colaborador') or '')
    cpf = re.sub(r'[.\s]', '', colaborador.split('-', 1)[0].strip())
    if cpf.isdigit():
        cpf = cpf.zfill(11)
    if not re.fullmatch(r'\d{11}', cpf):
        raise ValueError('CPF ausente ou inválido na coluna Colaborador.')
    valor = str(dados.get('Data_do_Registro') or '').strip()
    try:
        data = datetime.strptime(valor, '%Y-%m-%d').strftime('%d/%m/%Y')
    except ValueError as exc:
        raise ValueError('Data_do_Registro ausente ou inválida; esperado AAAA-MM-DD.') from exc
    return cpf, data


def escolher_rota(dados):
    classificacao = str(dados.get('Classificação da Falta')).strip().lower()
    motivo = str(dados.get('Motivo Alteração')).strip().lower()
    if motivo == '02.1 - apontamento ímpar':
        return 'impar'
    if classificacao == 'horário contratual previsto (problema no equipamento)':
        return 'horario'
    if classificacao == 'problema no equipamento - informar horário realizado':
        return 'informar'
    if classificacao in {'abandono', 'atraso', 'falta', 'suspensão', 'integração cliente',
                         'reciclagem', 'liberado pelo cliente'}:
        if motivo == '04.1 - faltas sem justificativa':
            return 'abono'
        if motivo == '09.1 - b.h. negativo':
            return 'bh'
    if classificacao == '02.1 - apontamento ímpar':
        return 'impar'
    return None


def criar_servico(rota, driver, dados, row_id, sheet_id, token, data):
    argumentos = dict(driver=driver, row_id=row_id, sheet_id=sheet_id,
                      token=token, data_registro=data)
    if rota == 'horario':
        return HorarioContratualPrevistoTemp(**argumentos)
    if rota == 'informar':
        intervalo = dados.get('Tempo de Intervalo')
        if intervalo is not None:
            horas, minutos = map(int, intervalo.split(':'))
            intervalo = timedelta(hours=horas, minutes=minutos)
        return InformarHorarioRealizadoTemp(**argumentos,
            entrada=dados.get('Marcação/Entrada'), saida=dados.get('Horário de Saída'),
            intervalo=intervalo)
    if rota in ('abono', 'bh'):
        classe = FaltaAbonoTemp if rota == 'abono' else FaltaDescontoBHTemp
        return classe(**argumentos, classificacao_falta_lancado=dados.get('Classificação da Falta'))
    hora = dados.get('Marcação/Entrada')
    if hora and hora != 'Preencher HC':
        hora = datetime.strptime(hora, '%H:%M').time()
    return ApontamentoImparTemp(**argumentos, hora_informada=hora)


def tratar(sessao, dados, row_id, sheet_id, token):
    rota = escolher_rota(dados)
    if rota is None:
        return recusa('Classificação ou motivo não atendido pelo robô de Temporários.')
    try:
        cpf, data = preparar_dados(dados)
        servico = criar_servico(rota, sessao.driver, dados, row_id, sheet_id, token, data)
    except ValueError as exc:
        return recusa('Dados inválidos no Smartsheet: ' + str(exc))

    if sessao.driver is None:
        driver = sessao.navegador()
        SeleniumUtils.login_motus(driver, settings.USER_MOTUS, settings.PASSWORD_MOTUS)
        WebDriverWait(driver, 30).until(EC.element_to_be_clickable(
            (By.XPATH, "//*[normalize-space(text())='Ponto']")))
        sessao.url_reinicio = driver.current_url
    else:
        driver = sessao.driver
        driver.get(sessao.url_reinicio)
        aguardar_livre(driver)
    try:
        pesquisar_temporario(driver, cpf, data)
    except ColaboradorNaoEncontrado as exc:
        return recusa(str(exc))
    servico.driver = driver
    if rota == 'impar':
        return normalizar_resultado_apontamento(servico.adjust(reavaliar=tem_recusa_anterior(dados)))
    return normalizar_resultado(servico.adjust())


class SmartsheetDispatcher:
    @staticmethod
    def main(worker_id: int, total_workers: int = 1, *, diagnostico=False, lote=None, somente_nao_tratados=False):
        return processar_lote(
            conectar(settings.SHEET_ID_TEMPORARIOS, lote),
            worker_id, total_workers, nome='temporarios', titulo='Temporarios',
            obrigatorias={'Colaborador'}, tratar=tratar,
            diagnostico=diagnostico, somente_nao_tratados=somente_nao_tratados or lote is not None)


if __name__ == '__main__':
    parser = argumentos('Temporários.')
    SmartsheetDispatcher.main(**vars(parser.parse_args()))

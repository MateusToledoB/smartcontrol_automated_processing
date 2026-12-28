from datetime import time
import unittest
from unittest.mock import Mock, patch

from selenium.common.exceptions import TimeoutException

from services.apontamento_impar import apontamento_impar as regular
from services.temporarios.apontamento_impar import apontamento_impar_temp as temporario
from utils import pesquisa_temporarios as pesquisa
from utils.resultado_apontamento import normalizar_resultado_apontamento


def resultado(updates):
    return {u["column"]: u["value"] for u in normalizar_resultado_apontamento(updates)}


class ResultadoApontamentoTest(unittest.TestCase):
    def test_preserva_recusa_mesmo_sem_status_valido(self):
        for status in (None, "Não Tratado", "Não tratado", "NÃ£o Tratado", "inesperado"):
            with self.subTest(status=status):
                updates = [{"column": "Motivo Recusa", "value": "Ponto fechado."}]
                if status is not None:
                    updates.append({"column": "Status", "value": status})
                self.assertEqual(resultado(updates), {
                    "Status": "Não Tratado", "Motivo Recusa": "Ponto fechado.",
                })

    def test_sem_motivo_identifica_o_que_faltou(self):
        for updates, trecho in (
            (None, "não retornou o resultado"),
            ([], "não retornou o resultado"),
            ([{"column": "Motivo Recusa", "value": "  "}], "não informou o status"),
            ([{"column": "Status", "value": "Não Tratado"}], "sem informar o motivo"),
            ([{"column": "Status", "value": "Pendente"}], "não reconhecido"),
        ):
            with self.subTest(updates=updates):
                retorno = resultado(updates)
                self.assertEqual(retorno["Status"], "Não Tratado")
                self.assertIn(trecho, retorno["Motivo Recusa"])
                self.assertIn("Conferir o ponto antes de repetir.", retorno["Motivo Recusa"])

    def test_sucesso_limpa_motivo(self):
        self.assertEqual(resultado([
            {"column": "Status", "value": "Tratado"},
            {"column": "Motivo Recusa", "value": "2 batidas encontradas"},
        ]), {"Status": "Tratado", "Motivo Recusa": ""})


class ConfirmacaoApontamentoTest(unittest.TestCase):
    def executar(self, modulo, resposta, *, batidas=None, hora="Preencher HC", cliques=1):
        driver = Mock()
        driver.find_elements.return_value = []
        salvar = Mock()
        salvar.is_displayed.return_value = True
        salvar.is_enabled.return_value = True

        def linha(registro):
            dia, horario = registro
            tr = Mock()
            tr.find_element.side_effect = lambda _, xpath: Mock(
                get_attribute=Mock(return_value=dia if xpath == "./td[2]" else horario))
            return tr

        registros = batidas or [("19/12/2026", "08:00")]

        def localizar(_, xpath):
            if xpath == "(//*[@title='Salvar'])[3]":
                return salvar
            campo = Mock()
            campo.is_displayed.return_value = "Aguarde..." not in xpath
            if "selected" in xpath:
                campo.get_attribute.return_value = "08:00 - 17:00"
            elif xpath == "data_jornada":
                campo.get_attribute.return_value = "19/12/2026"
            elif xpath.endswith("/tbody"):
                campo.find_elements.return_value = [Mock(), *map(linha, registros)] + [Mock()] * 4
            elif xpath.endswith("/td[2]"):
                campo.get_attribute.return_value = registros[0][0]
            elif xpath.endswith("/td[3]"):
                campo.get_attribute.return_value = registros[0][1]
            return campo

        driver.find_element.side_effect = localizar
        args = (driver, 1, 2, None, "19/12/2026", hora)
        if modulo is regular:
            servico = modulo.ApontamentoImpar(*args, gerente_regional=None)
        else:
            servico = modulo.ApontamentoImparTemp(*args)

        with (patch.object(modulo.SeleniumUtils, "iframe_acess"),
              patch.object(pesquisa, "time"),
              patch.object(modulo, "time"),
              patch.object(modulo.traceback, "print_exc"),
              patch.object(modulo, "aguardar_notificacao", side_effect=[resposta])):
            retorno = resultado(servico.adjust(reavaliar=batidas is not None))
        self.assertEqual(salvar.click.call_count, cliques, retorno)
        return retorno

    def test_data_sem_clique_e_confere_valor_apos_tab(self):
        driver = Mock()
        campo = Mock()
        campo.is_displayed.return_value = True
        campo.get_attribute.return_value = "18/12/2026"
        driver.find_element.return_value = campo
        with (patch.object(pesquisa, "time"), patch.object(pesquisa, "aguardar_livre"),
              patch.object(regular.EC, "invisibility_of_element_located", return_value=lambda _: True)):
            with self.assertRaises(ValueError):
                regular.selecionar_data_jornada(driver, "19/12/2026")
        campo.click.assert_not_called()
        campo.send_keys.assert_called_once_with(pesquisa.Keys.TAB)

    def test_reavalia_marcacao_ausente_uma_vez(self):
        retorno = self.executar(regular, "Registro realizado com sucesso",
                                batidas=[("19/12/2026", "08:00")])
        self.assertEqual(retorno, {"Status": "Tratado", "Motivo Recusa": ""})

    def test_reavalia_jornada_completa_sem_salvar(self):
        for modulo in (regular, temporario):
            registros = [("19/12/2026", "08:00"), ("19/12/2026", "17:00")]
            retorno = self.executar(modulo, None, batidas=registros, hora=time(17), cliques=0)
            self.assertEqual(retorno, {"Status": "Tratado", "Motivo Recusa": ""})
            retorno = self.executar(modulo, None, batidas=registros, hora=time(18), cliques=0)
            self.assertEqual(retorno["Status"], "Não Tratado")
            self.assertIn("horário informado não foi encontrado", retorno["Motivo Recusa"])

    def test_reavalia_todas_as_batidas_antes_de_salvar(self):
        registros = [("19/12/2026", h) for h in ("08:00", "12:00", "17:00")]
        retorno = self.executar(temporario, None, batidas=registros, cliques=0)
        self.assertEqual(retorno["Status"], "Não Tratado")
        self.assertIn("já registrada", retorno["Motivo Recusa"])

    def test_nao_salva_se_o_portal_exibir_outra_jornada(self):
        retorno = self.executar(regular, None, batidas=[("17/12/2026", "08:00")], cliques=0)
        self.assertEqual(retorno["Status"], "Não Tratado")
        self.assertIn("fora das datas", retorno["Motivo Recusa"])

    def test_tempo_esgotado_apos_salvar_nao_repete_marcacao(self):
        for modulo in (regular, temporario):
            with self.subTest(modulo=modulo):
                retorno = self.executar(modulo, TimeoutException())
                self.assertEqual(retorno["Status"], "Não Tratado")
                self.assertIn("após clicar em Salvar", retorno["Motivo Recusa"])
                self.assertIn("Conferir o ponto antes de repetir.", retorno["Motivo Recusa"])

    def test_preserva_resposta_do_portal(self):
        for modulo in (regular, temporario):
            for mensagem in ("Horário de registro já realizado", "Mensagem desconhecida"):
                with self.subTest(modulo=modulo, mensagem=mensagem):
                    retorno = self.executar(modulo, mensagem)
                    self.assertEqual(retorno["Status"], "Não Tratado")
                    self.assertIn(mensagem, retorno["Motivo Recusa"])

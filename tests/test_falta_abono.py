import unittest
from unittest.mock import Mock, patch

from selenium.common.exceptions import ElementClickInterceptedException, TimeoutException

from services.problema_no_equipamento import falta_abono as abono
from utils.pesquisa_temporarios import PontoFechado, abrir_editor_pe


class AberturaEditorTest(unittest.TestCase):
    def test_tabela_bloqueada_interrompe_espera_sem_clicar(self):
        driver = Mock()
        driver.execute_script.return_value = False
        cadeado = Mock()
        driver.find_elements.side_effect = lambda _, xpath: (
            [cadeado] if 'tr[2]' in xpath and 'Fechado' in xpath else [])
        with self.assertRaises(PontoFechado):
            abrir_editor_pe(driver, timeout=0)
        cadeado.click.assert_not_called()

    def test_link_editar_da_mesma_celula_so_e_usado_na_conferencia(self):
        driver = Mock()
        driver.execute_script.return_value = False
        link = Mock()
        seletor = '//*[@id="scroll_table_1"]/tbody/tr[3]/td[1]/a[@title="Editar"]'
        driver.find_elements.side_effect = lambda _, xpath: [link] if xpath == seletor else []
        with self.assertRaises(TimeoutException):
            abrir_editor_pe(driver, timeout=0)
        link.click.assert_not_called()
        abrir_editor_pe(driver, timeout=0, aceitar_link=True)
        link.click.assert_called_once_with()


class FaltaAbonoTest(unittest.TestCase):
    def setUp(self):
        self.driver = Mock()
        self.driver.find_elements.return_value = []
        self.servico = abono.FaltaAbono(
            self.driver, 17, 42, None, '19/12/2026', 'Falta', '00123', None, 'Obs', None)
        self.salvar = Mock()
        self.horario = Mock()
        self.horario.get_attribute.return_value = '08:00 - 17:00'
        self.duracao = Mock(text='-02:00')
        self.select = self.enterContext(patch.object(abono, 'Select')).return_value
        self.select.first_selected_option.text = 'Falta'
        self.espera = self.enterContext(patch.object(abono, 'WebDriverWait')).return_value
        self.espera.until.side_effect = [
            True, self.horario, self.duracao, Mock(), Mock(), Mock(), Mock(), self.salvar, True]
        for nome in ('abrir_editor_pe', 'aguardar_livre', 'selecionar_data_jornada', 'clicar'):
            self.enterContext(patch.object(abono, nome))
        self.enterContext(patch.object(abono, 'notificacoes_visiveis', return_value=set()))
        self.lancamento = self.enterContext(patch.object(
            abono.SeleniumUtils, 'verifica_lancamento', return_value=None))
        self.observar = self.enterContext(patch.object(
            abono.TreatmentRules, 'records_observation', return_value=None))

    def resultado(self):
        updates = self.servico.adjust()
        self.assertEqual(len(updates), 2)
        return {u['column']: u['value'] for u in updates}

    def test_interrupcao_na_data_identifica_etapa_e_nao_salva(self):
        abono.selecionar_data_jornada.side_effect = ElementClickInterceptedException('privado')
        resultado = self.resultado()
        self.assertEqual(resultado['Status'], 'Não Tratado')
        self.assertIn('selecionar a data da jornada', resultado['Motivo Recusa'])
        self.assertIn('Nenhum salvamento iniciado', resultado['Motivo Recusa'])
        self.assertNotIn('privado', resultado['Motivo Recusa'])
        self.salvar.click.assert_not_called()

    def test_ponto_fechado(self):
        abono.abrir_editor_pe.side_effect = TimeoutException()
        self.driver.find_elements.return_value = [Mock()]
        self.assertEqual(self.resultado()['Motivo Recusa'], 'ponto fechado')
        self.salvar.click.assert_not_called()

    def test_bloqueio_confirmado_na_abertura_nao_tenta_salvar(self):
        abono.abrir_editor_pe.side_effect = PontoFechado()
        self.assertEqual(self.resultado(), {'Status': 'Não Tratado', 'Motivo Recusa': 'ponto fechado'})
        self.salvar.click.assert_not_called()

    def jornada(self, total, *, data='19/12/2026', editor_aberto=True):
        self.driver.switch_to.frame.reset_mock()
        abono.selecionar_data_jornada.reset_mock()
        campo = Mock()
        campo.get_attribute.return_value = data
        linhas = []
        for i in range(total):
            linha = Mock()
            linha.find_element.side_effect = [
                Mock(get_attribute=Mock(return_value=data)),
                Mock(get_attribute=Mock(return_value=f'{8+i:02d}:00')),
            ]
            linhas.append(linha)
        self.driver.find_element.return_value.find_elements.return_value = [Mock(), *linhas] + [Mock()] * 4

        def localizar(_, seletor):
            if seletor == self.servico.FRAME_JORNADA:
                return [Mock()]
            if seletor == 'data_jornada' and (abono.selecionar_data_jornada.called
                                              or (editor_aberto and self.driver.switch_to.frame.called)):
                return [campo]
            return linhas if 'Incluído' in seletor else []

        self.driver.find_elements.side_effect = localizar
        self.espera.until.side_effect = None

    def test_timeout_com_batidas_pares_limpa_recusa_sem_salvar(self):
        abono.abrir_editor_pe.side_effect = TimeoutException()
        for total in (2, 4, 6, 8):
            with self.subTest(total=total):
                self.jornada(total)
                self.assertEqual(self.resultado(), {'Status': 'Tratado', 'Motivo Recusa': ''})
        abono.selecionar_data_jornada.assert_called_with(self.driver, '19/12/2026')
        abono.clicar.assert_not_called()
        self.salvar.click.assert_not_called()
        self.observar.assert_not_called()

    def test_timeout_sem_par_confirmado_preserva_recusa(self):
        abono.abrir_editor_pe.side_effect = TimeoutException()
        for total, data in ((0, '19/12/2026'), (1, '19/12/2026'), (3, '19/12/2026'), (2, '18/12/2026')):
            with self.subTest(total=total, data=data):
                self.jornada(total, data=data)
                self.assertEqual(self.resultado(), {'Status': 'Não Tratado', 'Motivo Recusa': abono.TIMEOUT_ABERTURA})
        self.salvar.click.assert_not_called()

    def test_timeout_com_editor_indisponivel_mantem_erro_original(self):
        abono.abrir_editor_pe.side_effect = TimeoutException()
        self.assertEqual(self.resultado(), {
            'Status': 'Não Tratado',
            'Motivo Recusa': 'Tempo esgotado ao abrir o editor de ponto (TimeoutException). Nenhum salvamento iniciado.',
        })
        abono.selecionar_data_jornada.assert_not_called()
        self.salvar.click.assert_not_called()

    def test_timeout_com_frame_de_resultados_permite_nova_abertura_so_para_conferir(self):
        self.jornada(2, editor_aberto=False)
        abono.abrir_editor_pe.side_effect = [TimeoutException(), None]
        self.assertEqual(self.resultado()['Status'], 'Tratado')
        abono.abrir_editor_pe.assert_called_with(self.driver, timeout=5, aceitar_link=True)
        self.salvar.click.assert_not_called()

    def test_timeout_apos_clique_reaproveita_editor_aberto(self):
        self.jornada(2)
        abono.aguardar_livre.side_effect = TimeoutException()
        self.assertEqual(self.resultado()['Status'], 'Tratado')
        abono.abrir_editor_pe.assert_called_once_with(self.driver)
        self.salvar.click.assert_not_called()

    def test_timeout_com_mudanca_na_contagem_preserva_recusa(self):
        self.jornada(2)
        self.driver.find_element.return_value.find_elements.return_value.append(Mock())
        abono.abrir_editor_pe.side_effect = TimeoutException()
        self.assertEqual(self.resultado(), {'Status': 'Não Tratado', 'Motivo Recusa': abono.TIMEOUT_ABERTURA})
        self.salvar.click.assert_not_called()

    def test_timeout_na_selecao_da_data_nao_aplica_regra(self):
        self.jornada(2)
        abono.selecionar_data_jornada.side_effect = TimeoutException()
        retorno = self.resultado()
        self.assertEqual(retorno['Status'], 'Não Tratado')
        self.assertIn('selecionar a data da jornada', retorno['Motivo Recusa'])
        self.salvar.click.assert_not_called()

    def test_justificativa_existente_nao_salva_de_novo(self):
        self.lancamento.return_value = 'Falta'
        self.assertEqual(self.resultado(), {'Status': 'Tratado', 'Motivo Recusa': 'Falta'})
        self.salvar.click.assert_not_called()

    def test_divergencia_mantem_recusa(self):
        self.lancamento.return_value = 'Abandono'
        self.assertEqual(self.resultado()['Motivo Recusa'], 'Lançamento Justificativa divergente')
        self.salvar.click.assert_not_called()

    def test_duracao_invalida(self):
        self.duracao.text = 'indisponível'
        motivo = self.resultado()['Motivo Recusa']
        self.assertIn('Duração inválida', motivo)
        self.assertIn('ler o tempo de falta', motivo)
        self.salvar.click.assert_not_called()

    def test_dia_de_folga(self):
        self.horario.get_attribute.return_value = 'FOLGA'
        self.assertEqual(self.resultado()['Motivo Recusa'], 'Dia de folga')
        self.salvar.click.assert_not_called()

    def test_motivo_nao_selecionado(self):
        self.select.first_selected_option.text = 'Outro'
        self.assertIn('não manteve a justificativa', self.resultado()['Motivo Recusa'])
        self.salvar.click.assert_not_called()

    def test_sucesso_confirmado(self):
        self.assertEqual(self.resultado(), {'Status': 'Tratado', 'Motivo Recusa': ''})
        self.salvar.click.assert_called_once_with()
        self.observar.assert_not_called()

    def test_timeout_de_confirmacao_nao_repete_salvamento(self):
        with patch.object(self.servico, '_confirmar_abono', side_effect=TimeoutException()):
            retorno = self.resultado()
        self.assertEqual(retorno['Status'], 'Não Tratado')
        self.assertIn('confirmar a justificativa', retorno['Motivo Recusa'])
        self.assertIn('Conferir o ponto antes de repetir', retorno['Motivo Recusa'])
        self.salvar.click.assert_called_once_with()

    def test_erro_de_observacao_apos_abono(self):
        self.duracao.text = '−03:01'
        self.observar.side_effect = TimeoutException()
        retorno = self.resultado()
        self.assertEqual(retorno['Status'], 'Não Tratado')
        self.assertIn('registrar a observação', retorno['Motivo Recusa'])
        self.assertIn('Conferir o ponto', retorno['Motivo Recusa'])
        self.salvar.click.assert_called_once_with()

    def test_negativa_cr(self):
        self.servico.classificacao_falta_lancado = 'Liberado pelo Cliente'
        with patch.object(abono.SmartsheetClient, 'return_validation_cr', return_value='NÃO'):
            self.assertEqual(self.resultado()['Motivo Recusa'], 'CR não autorizado')
        self.salvar.click.assert_not_called()

    def test_liberado_com_duas_batidas_sem_gerente(self):
        self.servico.classificacao_falta_lancado = 'Liberado pelo Cliente'
        self.driver.find_elements.side_effect = lambda _, xpath: [Mock(), Mock()] if 'Incluído' in xpath else []
        self.select.first_selected_option.text = 'Hora Justificada Empresa'
        with patch.object(abono.SmartsheetClient, 'return_validation_cr', return_value='SIM'):
            self.assertEqual(self.resultado()['Status'], 'Tratado')
        self.salvar.click.assert_called_once_with()

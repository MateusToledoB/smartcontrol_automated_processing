from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from orchestrators import processamento as lote
from orchestrators import smartsheet_dispatcher_ai as ai
from orchestrators import smartsheet_dispatcher_temp as temp
from utils.resultado_apontamento import falha_apontamento


class ReavaliacaoTest(unittest.TestCase):
    def setUp(self):
        pasta = Path(self.enterContext(TemporaryDirectory()))
        self.dados = {
            'Status': 'Não tratado', 'Motivo Recusa': 'Recusa anterior',
            'Motivo Alteração': '02.1 - Apontamento Ímpar',
            'Classificação da Falta': '', 'Data_do_Registro': '2026-12-19',
            'Colaborador': '00000000000', 'Link1': 'https://example.invalid',
            'Marcação/Entrada': 'Preencher HC',
        }
        colunas = [SimpleNamespace(title=c, id=i) for i, c in enumerate(self.dados, 1)]
        self.sheet = SimpleNamespace(id=42, columns=colunas)
        self.smart = Mock()
        self.smart.Sheets.get_row.side_effect = lambda *_: self.linha()
        self.smart.Sheets.update_rows.side_effect = self.atualizar
        self.servico = Mock()
        self.servico.adjust.return_value = [{'column': 'Status', 'value': 'Tratado'}]
        self.enterContext(patch.object(lote, 'PENDENTES', pasta))
        for modulo in (ai, temp, lote):
            self.enterContext(patch.object(modulo, 'settings', Mock(URL_API_MAPPING_SITE=None)))
        self.enterContext(patch.object(lote, 'signal'))
        self.enterContext(patch.object(lote, 'DriverFactory'))
        self.enterContext(patch.object(lote.SmartsheetClient, 'setup_smartsheet',
            return_value=(self.sheet, None, None, self.sheet.id, self.smart)))
        self.enterContext(patch.object(ai, 'ApontamentoImpar', return_value=self.servico))
        self.enterContext(patch.object(temp, 'criar_servico', return_value=self.servico))
        for nome in ('WebDriverWait', 'pesquisar_temporario', 'SeleniumUtils'):
            self.enterContext(patch.object(temp, nome))

    def linha(self):
        return SimpleNamespace(id=17, row_number=1, cells=[
            SimpleNamespace(column_id=c.id, value=self.dados[c.title])
            for c in self.sheet.columns])

    def atualizar(self, sheet_id, rows):
        self.assertEqual(sheet_id, self.sheet.id)
        self.assertEqual(rows[0].id, 17)
        for celula in rows[0].cells:
            self.dados[self.sheet.columns[celula.column_id - 1].title] = celula.value
        return SimpleNamespace(message='SUCCESS')

    def ciclo(self, modulo=ai, **opcoes):
        self.sheet.rows = [self.linha()]
        return modulo.SmartsheetDispatcher.main(1, **opcoes)

    def test_falha_na_data_volta_no_ciclo_normal_e_no_filtro_especifico(self):
        self.servico.adjust.return_value = falha_apontamento(
            'seleção da data da jornada', 'ElementClickInterceptedException', False)
        self.ciclo()
        self.ciclo()
        self.assertEqual(self.servico.adjust.call_count, 2)
        self.servico.adjust.return_value = [{'column': 'Status', 'value': 'Tratado'}]
        self.ciclo(repetir_falhas_data=True)
        self.ciclo(repetir_falhas_data=True)
        self.assertEqual(self.servico.adjust.call_count, 3)
        self.assertEqual(self.dados['Status'], 'Tratado')

    def test_filtro_especifico_mantem_demais_linhas(self):
        for status, motivo in [('Não Tratado', 'Marcação em dia de folga'),
                               ('Não Tratado', '02.1 - Falha em seleção da data da jornada '
                                '(TimeoutException). Conferir o ponto antes de repetir.'),
                               (None, None), ('Tratado', None)]:
            self.dados.update({'Status': status, 'Motivo Recusa': motivo})
            self.ciclo(repetir_falhas_data=True)
        self.servico.adjust.assert_not_called()
        self.smart.Sheets.update_rows.assert_not_called()

    def test_diagnostico_nao_envia_pendencia_nem_abre_portal(self):
        self.ciclo(diagnostico=True)
        caminho = lote.salvar_pendente(42, 17, self.servico.adjust.return_value, reavaliacao=self.dados)
        self.ciclo(diagnostico=True)
        self.assertTrue(caminho.exists())
        lote.DriverFactory.create_browser_driver.assert_not_called()
        self.smart.Sheets.update_rows.assert_not_called()

    def test_reprocessa_recusa_e_depois_ignora_sucesso(self):
        self.ciclo()
        self.ciclo()
        self.servico.adjust.assert_called_once_with(reavaliar=True)
        self.assertEqual(self.dados['Status'], 'Tratado')
        self.assertFalse(self.dados['Motivo Recusa'])

    def test_temporarios_reavalia_todas_as_rotas(self):
        self.dados['Motivo Alteração'] = ''
        self.dados['Classificação da Falta'] = 'Horário contratual previsto (problema no equipamento)'
        self.ciclo(temp)
        self.servico.adjust.assert_called_once_with()
        self.assertEqual(self.dados['Status'], 'Tratado')
        self.servico.adjust.reset_mock()
        self.dados['Status'] = 'Não Tratado'
        self.dados['Motivo Alteração'] = '02.1 - Apontamento Ímpar'
        self.ciclo(temp)
        self.servico.adjust.assert_called_once_with(reavaliar=True)
        self.assertEqual(self.dados['Status'], 'Tratado')

    def test_recusa_persistente_volta_em_todo_ciclo_sem_gravar_historico(self):
        self.servico.adjust.return_value = temp.recusa('Marcação em dia de folga')
        for modulo in (ai, temp):
            with self.subTest(modulo=modulo):
                self.servico.adjust.reset_mock()
                self.ciclo(modulo)
                self.ciclo(modulo)
                self.assertEqual(self.servico.adjust.call_count, 2)
                self.servico.adjust.assert_called_with(reavaliar=True)
                self.assertEqual(self.dados['Motivo Recusa'], 'Marcação em dia de folga')
                self.assertEqual(list(lote.PENDENTES.iterdir()), [])

    def test_rele_status_antes_de_abrir_ponto(self):
        with patch.dict(self.dados, {'Status': 'Tratado'}):
            atual = self.linha()
        self.smart.Sheets.get_row.side_effect = [atual]
        self.ciclo()
        self.servico.adjust.assert_not_called()
        self.smart.Sheets.update_rows.assert_not_called()

    def test_nao_sobrescreve_alteracao_manual(self):
        for coluna, valor in [('Status', 'Tratado'), ('Marcação/Entrada', '17:00'),
                              ('Motivo Recusa', 'Conferido manualmente')]:
            with self.subTest(coluna=coluna):
                caminho = lote.salvar_pendente(42, 17, self.servico.adjust.return_value,
                                               reavaliacao=self.dados)
                with patch.dict(self.dados, {coluna: valor}):
                    self.assertFalse(lote.sincronizar_pendente(self.smart, self.sheet, caminho))
                self.smart.Sheets.update_rows.assert_not_called()

    def test_sincroniza_pendencia_sem_refazer_ponto(self):
        self.smart.Sheets.update_rows.side_effect = RuntimeError('API indisponível')
        self.assertEqual(self.ciclo()['falhas'], 1)
        self.smart.Sheets.update_rows.side_effect = self.atualizar
        self.ciclo()
        self.servico.adjust.assert_called_once_with(reavaliar=True)
        self.assertEqual(self.dados['Status'], 'Tratado')

    def test_pendencia_antiga_nao_sobrescreve_recusa(self):
        lote.salvar_pendente(42, 17, self.servico.adjust.return_value)
        self.ciclo()
        self.servico.adjust.assert_not_called()
        self.smart.Sheets.update_rows.assert_not_called()

    def test_mantem_fluxo_original_para_status_vazio(self):
        self.dados.update({'Status': None, 'Motivo Recusa': None})
        self.ciclo()
        self.servico.adjust.assert_called_once_with(reavaliar=False)
        self.assertEqual(self.dados['Status'], 'Tratado')

    def test_confere_recusa_reenfileirada_manualmente(self):
        self.dados['Status'] = None
        self.ciclo()
        self.servico.adjust.assert_called_once_with(reavaliar=True)
        self.assertEqual(self.dados['Status'], 'Tratado')

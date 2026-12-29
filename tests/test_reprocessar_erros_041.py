from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as Obj
import unittest
from unittest.mock import Mock, patch

from orchestrators import reprocessar_erros_041 as revisao
from orchestrators import processamento as lote
from orchestrators import smartsheet_dispatcher_pe as pe


class Revisao041Test(unittest.TestCase):
    def setUp(self):
        self.dados = {
            'Motivo Alteração': '04.1 - Faltas sem justificativa', 'Classificação da Falta': 'Falta',
            'Status': 'Não Tratado', 'Motivo Recusa': 'erro não mapeado', 'CR': '00123',
            'Data_do_Registro': '2026-12-19', 'Link1': 'https://example.invalid',
            'Observação': None, 'Gerente_Regional': None,
        }
        colunas = [Obj(id=i, title=k) for i, k in enumerate(self.dados, 1)]
        self.sheet = Obj(id=42, columns=colunas)
        self.sheet.rows = [self.linha()]
        self.smart = Mock()
        self.smart.Sheets.get_row.side_effect = lambda *_: self.linha()
        self.smart.Sheets.update_rows.return_value.message = 'SUCCESS'
        pasta = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(lote, 'PENDENTES', pasta))
        self.enterContext(patch.object(lote, 'signal'))
        self.enterContext(patch.object(pe, 'settings'))
        self.enterContext(patch.object(pe.SmartsheetClient, 'setup_smartsheet',
            return_value=(self.sheet, None, None, 42, self.smart)))
        self.enterContext(patch.object(pe.SmartsheetClient, 'return_df_crs',
            return_value=Obj(columns=['CR', 'Hora Justificada Empresa', 'Dia Justificado Empresa'])))
        self.driver = self.enterContext(patch.object(lote.DriverFactory, 'create_browser_driver'))
        self.servico = Mock()
        self.servico.adjust = self.enterContext(patch.object(pe.FaltaAbono, 'adjust'))
        self.servico.adjust.return_value = [
            {'column': 'Status', 'value': 'Tratado'}, {'column': 'Motivo Recusa', 'value': ''}]

    def linha(self):
        return Obj(id=17, row_number=1, cells=[
            Obj(column_id=c.id, value=self.dados[c.title]) for c in self.sheet.columns])

    def test_somente_erros_antigos_041(self):
        self.assertTrue(revisao.erro_041(self.dados))
        for campo, valor in [('Motivo Alteração', '04.3 - Atrasos sem justificativa'),
                             ('Status', 'Tratado'), ('Status', None), ('Motivo Recusa', 'Dia de folga')]:
            self.assertFalse(revisao.erro_041({**self.dados, campo: valor}))

    def test_modo_padrao_so_consulta(self):
        revisao.main()
        self.driver.assert_not_called()
        self.smart.Sheets.update_rows.assert_not_called()

    def test_alteracao_manual_antes_de_abrir(self):
        self.dados['Status'] = 'Tratado'
        revisao.main(executar=True)
        self.driver.assert_not_called()
        self.smart.Sheets.update_rows.assert_not_called()

    def test_pendencia_reenvia_so_o_resultado(self):
        self.smart.Sheets.update_rows.side_effect = RuntimeError('indisponível')
        self.assertEqual(revisao.main(executar=True)['falhas'], 1)
        self.smart.Sheets.update_rows.side_effect = None
        revisao.main(executar=True)
        self.servico.adjust.assert_called_once_with()
        self.assertEqual(self.smart.Sheets.update_rows.call_count, 2)
        self.assertFalse(list(lote.PENDENTES.iterdir()))

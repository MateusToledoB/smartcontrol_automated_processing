from types import SimpleNamespace as Obj
import unittest
from unittest.mock import patch

from infrastructure.smartsheet import smartsheet_client
from orchestrators import smartsheet_dispatcher_pe as pe


class TimeoutAbonoPETest(unittest.TestCase):
    def setUp(self):
        self.url = None
        self.dados = {
            'Status': 'Não Tratado', 'Motivo Recusa': pe.TIMEOUT_ABERTURA,
            'Motivo Alteração': '04.1 - Faltas sem justificativa', 'Classificação da Falta': 'Falta',
            'Data_do_Registro': '2026-12-19', 'Link1': 'https://example.invalid',
        }
        self.colunas = [Obj(title=nome, id=i) for i, nome in enumerate(self.dados, 1)]
        self.enterContext(patch.object(pe, 'signal'))
        self.enterContext(patch.object(pe, 'send_execution_mapping'))
        self.enterContext(patch.object(pe, 'settings', Obj(SHEET_ID_PROBLEMA_NO_EQUIPAMENTO=42)))
        self.enterContext(patch.object(pe.SmartsheetClient, 'return_df_crs'))
        self.driver = self.enterContext(patch.object(pe.DriverFactory, 'create_browser_driver')).return_value
        self.smart = self.enterContext(patch.object(smartsheet_client.smartsheet, 'Smartsheet')).return_value
        self.smart.Sheets.get_sheet.side_effect = self.planilha
        self.smart.Sheets.update_rows.return_value.message = 'SUCCESS'
        self.ajustar = self.enterContext(patch.object(pe.FaltaAbono, 'adjust'))
        self.conferir = self.enterContext(patch.object(pe.FaltaAbono, 'conferir_timeout_abertura'))
        self.conferir.return_value = [
            {'column': 'Status', 'value': 'Tratado'}, {'column': 'Motivo Recusa', 'value': ''}]

    def planilha(self, sheet_id):
        linha = Obj(id=17, row_number=1, cells=[
            Obj(column_id=c.id, value=self.dados[c.title],
                hyperlink=Obj(url=self.url) if c.title == 'Link1' else None) for c in self.colunas])
        return Obj(id=sheet_id, columns=self.colunas, rows=[linha])

    def test_recusa_anterior_so_confere_e_limpa_motivo(self):
        pe.SmartsheetDispatcher.main(1)
        self.conferir.assert_called_once_with()
        self.ajustar.assert_not_called()
        self.smart.Sheets.update_rows.assert_called_once()
        sheet_id, rows = self.smart.Sheets.update_rows.call_args.args
        self.assertEqual((sheet_id, rows[0].id), (42, 17))
        self.assertEqual({c.column_id: c.value for c in rows[0].cells}, {1: 'Tratado', 2: ''})

    def test_sem_confirmacao_nao_regrava_recusa(self):
        self.conferir.return_value = []
        pe.SmartsheetDispatcher.main(1)
        self.conferir.assert_called_once_with()
        self.ajustar.assert_not_called()
        self.smart.Sheets.update_rows.assert_not_called()

    def test_status_limpo_com_timeout_ainda_faz_apenas_consulta(self):
        self.dados.update({'Status': None, 'Link1': 'Consultar ponto'})
        self.url = 'https://example.invalid/jornada'
        pe.SmartsheetDispatcher.main(1)
        self.driver.get.assert_called_once_with(self.url)
        self.conferir.assert_called_once_with()
        self.ajustar.assert_not_called()
        self.smart.Sheets.update_rows.assert_called_once()

    def test_preserva_edicao_durante_conferencia(self):
        def corrigir_linha():
            self.dados['Motivo Recusa'] = 'Revisado manualmente'
            return self.conferir.return_value

        self.conferir.side_effect = corrigir_linha
        pe.SmartsheetDispatcher.main(1)
        self.conferir.assert_called_once_with()
        self.smart.Sheets.update_rows.assert_not_called()

    def test_ignora_outros_resultados_e_rotas(self):
        for campo, valor in [('Status', 'Tratado'), ('Motivo Recusa', 'ponto fechado'),
                             ('Motivo Alteração', '09.1 - B.H. negativo'),
                             ('Classificação da Falta', 'Problema no equipamento - Informar horário realizado')]:
            with self.subTest(campo=campo), patch.dict(self.dados, {campo: valor}):
                pe.SmartsheetDispatcher.main(1)
        self.driver.get.assert_not_called()
        self.conferir.assert_not_called()
        self.ajustar.assert_not_called()

    def test_linha_nova_mantem_fluxo_normal(self):
        self.dados.update({'Status': None, 'Motivo Recusa': None})
        self.ajustar.return_value = self.conferir.return_value
        pe.SmartsheetDispatcher.main(1)
        self.ajustar.assert_called_once_with()
        self.conferir.assert_not_called()
        self.smart.Sheets.update_rows.assert_called_once()

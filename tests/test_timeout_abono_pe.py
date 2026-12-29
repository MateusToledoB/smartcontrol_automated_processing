from pathlib import Path
from tempfile import TemporaryDirectory
from orchestrators import processamento as lote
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
        self.enterContext(patch.object(lote, 'signal'))
        self.enterContext(patch.object(lote, 'PENDENTES', Path(self.enterContext(TemporaryDirectory()))))
        self.enterContext(patch.object(pe, 'settings', Obj(SHEET_ID_PROBLEMA_NO_EQUIPAMENTO=42, SHEET_ID_EXCECOES_VALIDAS=43)))
        self.enterContext(patch.object(pe.SmartsheetClient, 'return_df_crs',
            return_value=Obj(columns=['CR', 'Hora Justificada Empresa', 'Dia Justificado Empresa'])))
        self.driver = self.enterContext(patch.object(lote.DriverFactory, 'create_browser_driver')).return_value
        self.smart = self.enterContext(patch.object(smartsheet_client.smartsheet, 'Smartsheet')).return_value
        self.smart.Sheets.get_sheet.side_effect = self.planilha
        self.smart.Sheets.get_row.side_effect = lambda sid, _: self.planilha(sid).rows[0]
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

    def test_ignora_tratados_e_status_manuais(self):
        for status in ['Tratado', 'Em revisão']:
            with self.subTest(status=status), patch.dict(self.dados, {'Status': status}):
                pe.SmartsheetDispatcher.main(1)
        self.driver.get.assert_not_called()
        self.conferir.assert_not_called()
        self.ajustar.assert_not_called()

    def test_reavalia_demais_recusas_sem_exigir_timeout(self):
        self.dados['Motivo Recusa'] = 'ponto fechado'
        self.ajustar.return_value = self.conferir.return_value
        pe.SmartsheetDispatcher.main(1, somente_nao_tratados=True)
        self.ajustar.assert_called_once_with()
        self.conferir.assert_not_called()
        self.smart.Sheets.update_rows.assert_called_once()

    def test_reavalia_outras_rotas_sem_aplicar_regra_de_timeout(self):
        for campo, valor, classe in [
                ('Motivo Alteração', '09.1 - B.H. negativo', pe.FaltaDescontoBH),
                ('Classificação da Falta', 'Problema no equipamento - Informar horário realizado',
                 pe.InformarHorarioRealizado),
                ('Classificação da Falta', 'Horário contratual Previsto (Problema no Equipamento)',
                 pe.HorarioContratualPrevisto)]:
            with patch.dict(self.dados, {campo: valor}), patch.object(classe, 'adjust') as ajuste:
                ajuste.return_value = self.conferir.return_value
                pe.SmartsheetDispatcher.main(1)
                ajuste.assert_called_once_with()
        self.conferir.assert_not_called()

    def test_linha_nova_mantem_fluxo_normal(self):
        self.dados.update({'Status': None, 'Motivo Recusa': None})
        self.ajustar.return_value = self.conferir.return_value
        pe.SmartsheetDispatcher.main(1)
        self.ajustar.assert_called_once_with()
        self.conferir.assert_not_called()
        self.smart.Sheets.update_rows.assert_called_once()

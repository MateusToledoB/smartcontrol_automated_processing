import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as Obj
import unittest
from unittest.mock import Mock, patch

from orchestrators import processamento as lote
from orchestrators import smartsheet_dispatcher_ai as ai


class ProcessamentoTest(unittest.TestCase):
    def setUp(self):
        self.pasta = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(lote, 'PENDENTES', self.pasta))
        self.enterContext(patch.object(lote, 'signal'))
        self.enterContext(patch.object(lote, 'settings', Obj(URL_API_MAPPING_SITE=None)))
        self.driver = self.enterContext(patch.object(lote.DriverFactory, 'create_browser_driver'))
        self.sheet = Obj(id=42, columns=[Obj(id=i, title=c) for i, c in enumerate(
            ('Status', 'Motivo Recusa', 'Motivo Alteração', 'Marcação/Entrada',
             'Data_do_Registro', 'Link1', 'Tempo de Intervalo'))])
        self.sheet.rows = [self.linha(i) for i in range(1, 4)]
        self.smart = Mock()
        self.smart.Sheets.get_row.side_effect = lambda _, i: self.sheet.rows[i - 1]
        self.smart.Sheets.update_rows.return_value = Obj(message='SUCCESS')
        self.tratar = Mock(return_value=[{'column': 'Status', 'value': 'Tratado'}])

    def linha(self, i, status='Não Tratado'):
        valores = (status, 'Anterior', '02.1 - Apontamento Ímpar', '08:00',
                   '2026-12-19', 'https://example.invalid', None)
        return Obj(id=i, row_number=i, cells=[
            Obj(column_id=j, value=v) for j, v in enumerate(valores)])

    def executar(self, **opcoes):
        return lote.processar_lote(
            (self.sheet, None, None, 42, self.smart), 1, 1, nome='teste', titulo='Teste',
            obrigatorias=set(), tratar=self.tratar, **opcoes)

    def test_somente_recusas_sem_incluir_novas_ou_tratadas(self):
        self.sheet.rows = [self.linha(i, s) for i, s in enumerate(
            (None, '', 'Tratado', 'Aguardando', ' NÃO   TRATADO  ', 'Nao tratado'), 1)]
        self.executar(somente_nao_tratados=True)
        self.assertEqual([c.args[2] for c in self.tratar.call_args_list], [5, 6])

    def test_erro_leitura_e_erro_tratamento_nao_bloqueiam_terceira(self):
        self.smart.Sheets.get_row.side_effect = [
            TimeoutError(), self.linha(2), self.linha(3), self.linha(3)]
        self.tratar.side_effect = [RuntimeError(), self.tratar.return_value]
        resumo = self.executar()
        self.assertEqual(resumo['falhas'], 2)
        self.assertEqual(resumo['Tratado'], 1)
        self.assertEqual(self.smart.Sheets.update_rows.call_args.args[1][0].id, 3)

    def test_erro_sync_e_reenvio_nao_repetem_acao_nem_travam_proxima(self):
        self.smart.Sheets.update_rows.side_effect = [
            RuntimeError(), Obj(message='SUCCESS'), Obj(message='SUCCESS')]
        resumo = self.executar()
        self.assertEqual((resumo['falhas'], resumo['Tratado']), (1, 2))
        self.assertTrue((self.pasta / '42_1.json').exists())
        self.tratar.reset_mock()
        self.smart.Sheets.update_rows.side_effect = [
            TimeoutError(), Obj(message='SUCCESS'), Obj(message='SUCCESS')]
        self.executar()
        self.assertEqual([c.args[2] for c in self.tratar.call_args_list], [2, 3])
        self.assertTrue((self.pasta / '42_1.json').exists())

    def test_falha_do_navegador_recria_sessao_para_proxima(self):
        ruim, bom = Mock(), Mock()
        ruim.get.side_effect = TimeoutError()
        ruim.quit.side_effect = RuntimeError()
        self.driver.side_effect = [ruim, bom]
        self.tratar = ai.tratar
        with patch.object(ai.ApontamentoImpar, 'adjust', return_value=[
                {'column': 'Status', 'value': 'Tratado'}]) as ajustar:
            resumo = self.executar()
        self.assertEqual(ajustar.call_count, 2)
        self.assertEqual((resumo['falhas'], resumo['Tratado']), (1, 2))
        ruim.quit.assert_called_once()
        bom.quit.assert_called_once()

    def test_edicao_manual_de_intervalo_preservada(self):
        editada = self.linha(1)
        editada.cells[-1].value = '01:00'
        self.sheet.rows = [self.linha(1)]
        self.smart.Sheets.get_row.side_effect = [self.linha(1), editada]
        self.assertEqual(self.executar()['alteradas'], 1)
        self.smart.Sheets.update_rows.assert_not_called()

    def test_lote_de_outro_sheet_ou_ids_inesperados(self):
        caminho = self.pasta / 'lista.json'
        caminho.write_text(json.dumps({'sheet_id': 42, 'rows': [1, 2]}))
        with patch.object(lote.SmartsheetClient, 'criar_cliente', return_value=self.smart), \
                patch.object(lote, 'settings', SMARTSHEET_TOKEN='teste'):
            with self.assertRaises(ValueError):
                lote.conectar(43, caminho)
            self.smart.Sheets.get_sheet.return_value = self.sheet
            with self.assertRaises(ValueError):
                lote.conectar(42, caminho)
            self.smart.Sheets.get_sheet.assert_called_once_with(42, row_ids=[1, 2])

    def test_sessao_perdida_dentro_do_servico_nao_custa_mais_uma_linha(self):
        ruim, bom = Mock(), Mock()
        ruim.switch_to.default_content.side_effect = lote.InvalidSessionIdException()
        self.driver.side_effect = [ruim, bom]
        self.tratar = ai.tratar
        with patch.object(ai.ApontamentoImpar, 'adjust', side_effect=[
                lote.recusa('Falha de sessão'), self.sucesso(), self.sucesso()]) as ajustar:
            resumo = self.executar()
        self.assertEqual(ajustar.call_count, 3)
        self.assertEqual((resumo['falhas'], resumo['Tratado']), (0, 2))
        ruim.quit.assert_called_once()
        self.assertEqual(bom.get.call_count, 2)

    @staticmethod
    def sucesso():
        return [{'column': 'Status', 'value': 'Tratado'}]

    def test_recusa_sem_mensagem_do_portal_preserva_motivo_anterior(self):
        self.tratar.return_value = lote.normalizar_resultado(lote.recusa(''))
        resumo = self.executar()
        self.assertEqual(resumo['Não Tratado'], 3)
        self.smart.Sheets.update_rows.assert_not_called()

    def test_resultado_local_de_outra_linha_nao_e_enviado(self):
        arquivo = lote.salvar_pendente(42, 2, self.sucesso(), origem=lote.mapear_linha(
            self.sheet, self.sheet.rows[1]))
        destino = arquivo.with_name('42_1.json')
        arquivo.rename(destino)
        with self.assertRaises(ValueError):
            lote.sincronizar_pendente(self.smart, self.sheet, destino)
        self.smart.Sheets.update_rows.assert_not_called()

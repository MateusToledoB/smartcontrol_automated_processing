"""Revisão pontual das recusas genéricas do 04.1. Sem --executar, apenas conta."""
import argparse
from datetime import datetime

from core.settings import settings
from infrastructure.smartsheet.smartsheet_client import SmartsheetClient
from orchestrators.smartsheet_dispatcher_pe import SmartsheetDispatcher
from orchestrators.smartsheet_dispatcher_temp import (
    PENDENTES, mapear_linha, nao_tratado, salvar_pendente, sincronizar_pendente,
)
from services.problema_no_equipamento.falta_abono import FaltaAbono
from utils.driver_factory import DriverFactory
from utils.resultado_apontamento import normalizar_texto


def erro_041(dados):
    return (
        nao_tratado(dados)
        and normalizar_texto(dados.get('Motivo Alteração')).casefold() == '04.1 - faltas sem justificativa'
        and normalizar_texto(dados.get('Motivo Recusa')).casefold() == 'erro não mapeado'
    )


def main(*, executar=False):
    if not settings.SHEET_ID_PROBLEMA_NO_EQUIPAMENTO or not settings.SMARTSHEET_TOKEN:
        raise ValueError("Configure SHEET_ID_PROBLEMA_NO_EQUIPAMENTO e SMARTSHEET_TOKEN.")
    sheet, _, token, sheet_id, smart = SmartsheetClient.setup_smartsheet(
        settings.SHEET_ID_PROBLEMA_NO_EQUIPAMENTO)
    smart.errors_as_exceptions(True)
    colunas = {c.title: c.id for c in sheet.columns}
    obrigatorias = {'Status', 'Motivo Recusa', 'Motivo Alteração', 'Classificação da Falta',
                    'Data_do_Registro', 'CR', 'Gerente_Regional', 'Observação', 'Link1'}
    faltantes = obrigatorias - colunas.keys()
    if faltantes:
        raise ValueError('Colunas ausentes: ' + ', '.join(sorted(faltantes)))
    linhas = [r for r in sheet.rows if erro_041(mapear_linha(sheet, r))]
    print(f'[04.1] Recusas com erro não mapeado: {len(linhas)}')
    if not executar or not linhas:
        return

    if not settings.SHEET_ID_EXCECOES_VALIDAS:
        raise ValueError("Configure SHEET_ID_EXCECOES_VALIDAS para validar os CRs.")
    df_cr = SmartsheetClient.return_df_crs()
    if not {'CR', 'Hora Justificada Empresa', 'Dia Justificado Empresa'} <= set(df_cr.columns):
        raise ValueError("A planilha de exceções não contém as autorizações de CR esperadas.")
    driver = None
    total = 0
    try:
        for linha in linhas:
            caminho = PENDENTES / f'{sheet_id}_{linha.id}.json'
            if caminho.is_file():
                total += int(sincronizar_pendente(smart, sheet, caminho))
                continue
            atual = smart.Sheets.get_row(sheet.id, linha.id)
            dados = mapear_linha(sheet, atual)
            if not erro_041(dados):
                continue
            celula = next((c for c in atual.cells if c.column_id == colunas['Link1']), None)
            link = getattr(getattr(celula, 'hyperlink', None), 'url', None) or dados.get('Link1')
            try:
                data = datetime.strptime(str(dados.get('Data_do_Registro')), '%Y-%m-%d').strftime('%d/%m/%Y')
            except ValueError:
                print(f'[04.1] Linha {linha.row_number} ignorada por data inválida.')
                continue
            if not isinstance(link, str) or not link.startswith('https://'):
                print(f'[04.1] Linha {linha.row_number} ignorada por Link1 inválido.')
                continue
            if driver is None:
                driver = DriverFactory.create_browser_driver()
            driver.switch_to.default_content()
            driver.get(link)
            cr = dados.get('CR')
            servico = FaltaAbono(
                driver=driver, row_id=linha.id, sheet_id=sheet_id, token=token,
                data_registro=data, cr_number=str(cr).strip()[:5].zfill(5) if cr else None,
                df_cr=df_cr, observacao=dados.get('Observação') or 'Sem justificativa',
                gerente_regional=dados.get('Gerente_Regional'),
                classificacao_falta_lancado=SmartsheetDispatcher.corrigir_classificacao_falta(
                    dados.get('Classificação da Falta')))
            updates = servico.adjust()
            caminho = salvar_pendente(sheet_id, linha.id, updates, reavaliacao=dados)
            total += int(sincronizar_pendente(smart, sheet, caminho))
            print(f'[04.1] Linha {linha.row_number} | Resultado: {updates}', flush=True)
    finally:
        if driver is not None:
            driver.quit()
        print(f'[04.1] Resultados sincronizados: {total}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--executar', action='store_true', help='Reabrir as jornadas e processar as recusas.')
    main(**vars(parser.parse_args()))

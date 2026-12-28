"""Apontamento ímpar: validação e resultado por linha, sem repetir salvamentos."""
import argparse
from datetime import datetime
import re
import signal
import traceback

from core.settings import settings
from infrastructure.smartsheet.smartsheet_client import SmartsheetClient
from infrastructure.frontend_mapping.api_mapping_site import send_execution_mapping
from services.apontamento_impar.apontamento_impar import ApontamentoImpar
from utils.driver_factory import DriverFactory
from utils.resultado_apontamento import normalizar_resultado_apontamento
from orchestrators.smartsheet_dispatcher_temp import (
    mapear_linha, recusa, salvar_pendente, nao_tratado, tem_recusa_anterior, pode_processar,
    sincronizar_pendente, PENDENTES,
)


def falha_data_sem_salvar(dados):
    motivo = str(dados.get('Motivo Recusa') or '').strip()
    return (nao_tratado(dados)
            and motivo.startswith('02.1 - Falha em seleção da data da jornada (')
            and motivo.endswith('). Nenhum salvamento de marcação iniciado.'))


def elegivel(dados, *, repetir_falhas_data=False):
    if str(dados.get('Motivo Alteração')).strip().casefold() != '02.1 - apontamento ímpar':
        return False
    if repetir_falhas_data:
        return falha_data_sem_salvar(dados)
    return pode_processar(dados, apontamento=True)


def validar_hora(valor):
    if valor is None or valor == '' or valor == 'Preencher HC':
        return valor
    texto = str(valor).strip()
    if not re.fullmatch(r'(?:[01]?\d|2[0-3]):[0-5]\d', texto):
        raise ValueError('Marcação/Entrada deve conter horário HH:MM ou Preencher HC.')
    return datetime.strptime(texto, '%H:%M').time()


def painel(total, inicio, running):
    if not settings.URL_API_MAPPING_SITE:
        return
    try:
        send_execution_mapping('apontamento_impar', 'Apontamento impar',
                               total, inicio, running=running)
    except Exception:
        print('[dispatcher_ai] Falha no painel de acompanhamento.')
        traceback.print_exc()


class SmartsheetDispatcher:
    @staticmethod
    def main(worker_id: int, total_workers: int = 1, *, diagnostico=False, repetir_falhas_data=False):
        if total_workers < 1 or not 1 <= worker_id <= total_workers:
            raise ValueError('worker_id deve estar entre 1 e total_workers.')
        stop_requested = False

        def encerrar(signum, _frame):
            nonlocal stop_requested
            stop_requested = True
            print(f'[dispatcher_ai] Sinal {signum}; finalizando a linha atual.')

        signal.signal(signal.SIGTERM, encerrar)
        signal.signal(signal.SIGINT, encerrar)
        sheet, _, token, sheet_id, smart = SmartsheetClient.setup_smartsheet(
            settings.SHEET_ID_APONTAMENTO_IMPAR)
        smart.errors_as_exceptions(True)
        obrigatorias = {'Status', 'Motivo Recusa', 'Data_do_Registro',
                        'Motivo Alteração', 'Marcação/Entrada', 'Link1'}
        faltantes = obrigatorias - {c.title for c in sheet.columns}
        if faltantes:
            raise ValueError('Colunas ausentes: ' + ', '.join(sorted(faltantes)))
        base, resto = divmod(len(sheet.rows), total_workers)
        indice = worker_id - 1
        start = indice * base + min(indice, resto)
        end = start + base + int(indice < resto)
        linhas = sheet.rows[start:end]
        total = 0
        inicio = datetime.now()
        driver = None
        selecionadas = []
        pendencias = []
        recusadas = falhas_data = 0
        for row in linhas:
            caminho = PENDENTES / f'{sheet_id}_{row.id}.json'
            if caminho.is_file():
                pendencias.append(caminho)
                continue
            dados = mapear_linha(sheet, row)
            if str(dados.get('Motivo Alteração')).strip().casefold() != '02.1 - apontamento ímpar':
                continue
            if nao_tratado(dados):
                recusadas += 1
                falhas_data += int(falha_data_sem_salvar(dados))
            if elegivel(dados, repetir_falhas_data=repetir_falhas_data):
                selecionadas.append(row)
        print(f'[dispatcher_ai] Não Tratado: {recusadas} | '
              f'Falhas na data antes de salvar: {falhas_data} | Pendências: {len(pendencias)} | '
              f'Selecionadas: {len(selecionadas)}')
        if diagnostico:
            return
        # A execução direcionada não altera resultados de outras linhas.
        if not repetir_falhas_data:
            for caminho in pendencias:
                total += int(sincronizar_pendente(smart, sheet, caminho))
        painel(total, inicio, True)
        try:
            for row in selecionadas:
                if stop_requested:
                    break
                atual = smart.Sheets.get_row(sheet.id, row.id)
                dados = mapear_linha(sheet, atual)
                if not elegivel(dados, repetir_falhas_data=repetir_falhas_data):
                    continue
                reavaliacao = dados if tem_recusa_anterior(dados) else None
                fase = 'validacao'
                try:
                    hora = validar_hora(dados.get('Marcação/Entrada'))
                    data = datetime.strptime(str(dados.get('Data_do_Registro')), '%Y-%m-%d').strftime('%d/%m/%Y')
                    celula_link = next((c for c in atual.cells
                        if c.column_id == next(col.id for col in sheet.columns if col.title == 'Link1')), None)
                    link = getattr(getattr(celula_link, 'hyperlink', None), 'url', None) or dados.get('Link1')
                    if not isinstance(link, str) or not link.startswith(('http://', 'https://')):
                        raise ValueError('Link1 ausente ou inválido.')
                    print(f'[dispatcher_ai] Linha {row.row_number} | Data {data}')
                    fase = 'abertura do ponto'
                    if driver is None:
                        driver = DriverFactory.create_browser_driver()
                    driver.switch_to.default_content()
                    driver.get(link)
                    fase = 'tratamento'
                    servico = ApontamentoImpar(driver=driver, row_id=row.id,
                        sheet_id=sheet_id, token=token, data_registro=data,
                        hora_informada=hora, gerente_regional=dados.get('Gerente_Regional'))
                    updates = normalizar_resultado_apontamento(
                        servico.adjust(reavaliar=reavaliacao is not None))
                except Exception as exc:
                    traceback.print_exc()
                    if fase == 'validacao':
                        updates = recusa('Dados inválidos no Smartsheet: ' + str(exc))
                    else:
                        updates = recusa(f'Falha na etapa de {fase}: {type(exc).__name__}. '
                            'Tratamento não confirmado; conferir o ponto antes de repetir.')
                print(f'[dispatcher_ai] Linha {row.row_number} | Resultado: {updates}')
                # Falha da API encerra o ciclo preservando o resultado para replay.
                caminho = salvar_pendente(sheet_id, row.id, updates, reavaliacao=reavaliacao)
                total += int(sincronizar_pendente(smart, sheet, caminho))
                painel(total, inicio, True)
        finally:
            if driver is not None:
                try:
                    driver.quit()
                except Exception:
                    traceback.print_exc()
            painel(total, inicio, False)
            print(f'[dispatcher_ai] Ciclo encerrado: {total} resultados sincronizados.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Processamento de apontamento ímpar (02.1).')
    parser.add_argument('worker_id', type=int, nargs='?', default=1)
    parser.add_argument('total_workers', type=int, nargs='?', default=1)
    parser.add_argument('--diagnostico', action='store_true',
                        help='Apenas conta as linhas, sem abrir o portal ou escrever na planilha.')
    parser.add_argument('--repetir-falhas-data', action='store_true',
                        help='Somente falhas na seleção da data sem início de salvamento.')
    SmartsheetDispatcher.main(**vars(parser.parse_args()))

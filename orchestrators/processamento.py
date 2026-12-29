"""Ciclo único por partição, com confirmação e recuperação por linha."""
import argparse
from collections import Counter
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import signal
from urllib.parse import urlsplit

import smartsheet
from selenium.common.exceptions import InvalidSessionIdException, NoSuchWindowException

from core.settings import settings
from infrastructure.frontend_mapping.api_mapping_site import send_execution_mapping
from infrastructure.smartsheet.smartsheet_client import SmartsheetClient
from utils.driver_factory import DriverFactory
from utils.resultado_apontamento import normalizar_texto


PENDENTES = Path(os.getenv('TEMPORARIOS_PENDING_DIR') or
                 Path(__file__).resolve().parents[1] / 'storage' / 'temporarios_pendentes')


def recusa(motivo):
    return [{'column': 'Status', 'value': 'Não Tratado'},
            {'column': 'Motivo Recusa', 'value': motivo}]


def mapear_linha(sheet, linha):
    colunas = {c.id: c.title for c in sheet.columns}
    return {colunas.get(c.column_id): SmartsheetClient.valor_ou_link(c)
            if colunas.get(c.column_id) == 'Link1' else c.value for c in linha.cells}


def normalizar_resultado(updates):
    valores = {u['column']: '' if u.get('value') is None else u['value'] for u in (updates or [])}
    if valores.get('Status') not in ('Tratado', 'Não Tratado'):
        return recusa('Serviço não retornou confirmação do resultado. Conferir o ponto antes de repetir.')
    if valores['Status'] == 'Tratado':
        valores['Motivo Recusa'] = ''
    elif not normalizar_texto(valores.get('Motivo Recusa')):
        # Uma resposta vazia do portal não deve apagar a recusa anterior.
        valores.pop('Motivo Recusa', None)
    return [{'column': c, 'value': v} for c, v in valores.items()]


def _assinatura_apontamento(dados):
    # Usada só enquanto o envio está pendente, para não sobrescrever edições manuais.
    campos = ('Motivo Alteração', 'Classificação da Falta', 'Data_do_Registro',
              'Marcação/Entrada', 'Colaborador', 'Link1', 'Motivo Recusa')
    if str(dados.get('Motivo Alteração')).strip().casefold() == '04.1 - faltas sem justificativa':
        campos += ('CR', 'Gerente_Regional', 'Observação')
    valores = [nao_tratado(dados)] + [dados.get(c) or '' for c in campos]
    return hashlib.sha256(json.dumps(valores, default=str).encode()).hexdigest()


def nao_tratado(dados):
    return normalizar_texto(dados.get('Status')).casefold() in ('não tratado', 'nao tratado')


def status_vazio(dados):
    status = dados.get('Status')
    return status is None or (isinstance(status, str) and not status.strip())


def tem_recusa_anterior(dados):
    # Também confere o ponto quando alguém já limpou o Status para reenfileirar.
    return nao_tratado(dados) or (status_vazio(dados) and bool(dados.get('Motivo Recusa')))


def pode_processar(dados, *, somente_nao_tratados=False):
    return nao_tratado(dados) or (not somente_nao_tratados and status_vazio(dados))


def _assinatura(dados):
    campos = ('Status', 'Motivo Recusa', 'Motivo Alteração', 'Classificação da Falta',
              'Colaborador', 'Data_do_Registro', 'Link1', 'Marcação/Entrada', 'Horário de Saída',
              'Tempo de Intervalo', 'CR', 'Gerente_Regional', 'Observação',
              'Classificação da H.E.', 'N° MRH', 'CR Cobertura')
    valores = [dados.get(c) for c in campos]
    return hashlib.sha256(json.dumps(valores, default=str).encode()).hexdigest()


def salvar_pendente(sheet_id, row_id, updates, *, origem=None, reavaliacao=None):
    PENDENTES.mkdir(parents=True, exist_ok=True)
    destino = PENDENTES / f'{sheet_id}_{row_id}.json'
    # Um arquivo por linha permite que workers distintos gravem sem misturar resultados.
    temporario = destino.with_suffix(f'.{os.getpid()}.tmp')
    item = {'sheet_id': sheet_id, 'row_id': row_id, 'updates': updates}
    if origem is not None:
        item['origem'] = _assinatura(origem)
    elif reavaliacao is not None:
        item['reavaliacao'] = _assinatura_apontamento(reavaliacao)
    temporario.write_text(json.dumps(item, ensure_ascii=False), encoding='utf-8')
    os.replace(temporario, destino)
    return destino


def sincronizar_pendente(smart, sheet, caminho):
    item = json.loads(caminho.read_text(encoding='utf-8'))
    if str(item['sheet_id']) != str(sheet.id):
        raise ValueError('Resultado pendente pertence a outra planilha.')
    if caminho.stem != f"{sheet.id}_{item['row_id']}":
        raise ValueError('Resultado pendente pertence a outra linha.')
    coluna_ids = {c.title: c.id for c in sheet.columns}
    atual = smart.Sheets.get_row(sheet.id, item['row_id'])
    dados = mapear_linha(sheet, atual)
    # Uma reavaliação só pode atualizar a mesma recusa que originou a tentativa.
    # Resultados antigos sem assinatura exigem Status vazio.
    anterior = item.get('reavaliacao')
    if item.get('origem'):
        confere = pode_processar(dados) and _assinatura(dados) == item['origem']
    elif anterior:
        confere = tem_recusa_anterior(dados) and _assinatura_apontamento(dados) == anterior
    else:
        confere = dados.get('Status') is None
    if not confere:
        caminho.unlink(missing_ok=True)
        return False
    row = smartsheet.models.Row()
    row.id = item['row_id']
    row.cells = [{'column_id': coluna_ids[u['column']],
                  'value': '' if u.get('value') is None else u['value']}
                 for u in item['updates']]
    response = smart.Sheets.update_rows(sheet.id, [row])
    if getattr(response, 'message', None) != 'SUCCESS':
        raise RuntimeError('Smartsheet não confirmou a atualização; resultado mantido em arquivo.')
    caminho.unlink(missing_ok=True)
    return True


class SemRegra(Exception):
    """Não aplicar o tratamento de outra classificação à linha."""


class Sessao:
    def __init__(self):
        self.driver = None

    def preparar_proxima_linha(self):
        # Alguns serviços convertem a perda da sessão em recusa. Descartar
        # a sessão antes de iniciar a próxima linha evita perder essa linha.
        if self.driver is not None:
            try:
                self.driver.switch_to.default_content()
            except (InvalidSessionIdException, NoSuchWindowException):
                self.fechar()

    def navegador(self):
        if self.driver is None:
            self.driver = DriverFactory.create_browser_driver()
        return self.driver

    def abrir(self, dados):
        link = dados.get('Link1')
        if not isinstance(link, str) or urlsplit(link).scheme != 'https' or not urlsplit(link).hostname:
            raise ValueError('Link1 ausente ou inválido.')
        driver = self.navegador()
        driver.get(link)
        return driver

    def fechar(self):
        driver, self.driver = self.driver, None
        if driver is not None:
            try:
                driver.quit()
            except Exception as exc:
                print(f'Falha ao encerrar navegador ({type(exc).__name__}).', flush=True)


def data_registro(dados):
    try:
        return datetime.strptime(str(dados.get('Data_do_Registro')), '%Y-%m-%d').strftime('%d/%m/%Y')
    except ValueError as exc:
        raise ValueError('Data_do_Registro ausente ou inválida.') from exc


def conectar(sheet_id, lote=None):
    """Restringe a consulta aos IDs do lote salvo, mesmo que surjam novas recusas."""
    if lote is None:
        return SmartsheetClient.setup_smartsheet(sheet_id)
    dados = json.loads(Path(lote).read_text(encoding='utf-8'))
    if str(dados['sheet_id']) != str(sheet_id) or not dados['rows']:
        raise ValueError('Lote vazio ou pertencente a outra planilha.')
    ids = set(map(int, dados['rows']))
    smart = SmartsheetClient.criar_cliente(settings.SMARTSHEET_TOKEN)
    sheet = smart.Sheets.get_sheet(sheet_id, row_ids=sorted(ids))
    if str(sheet.id) != str(sheet_id) or any(linha.id not in ids for linha in sheet.rows):
        raise ValueError('A consulta retornou dados fora do lote.')
    ausentes = ids - {linha.id for linha in sheet.rows}
    if ausentes:
        print(f'Linhas do lote ausentes na planilha: {len(ausentes)}', flush=True)
    return sheet, sheet.rows, settings.SMARTSHEET_TOKEN, sheet_id, smart


def processar_lote(conexao, worker_id, total_workers, *, nome, titulo, obrigatorias, tratar,
                   somente_nao_tratados=False, diagnostico=False, filtro=None):
    if not 1 <= worker_id <= total_workers:
        raise ValueError('worker_id deve estar entre 1 e total_workers.')
    sheet, _, token, sheet_id, smart = conexao
    faltantes = {'Status', 'Motivo Recusa', 'Data_do_Registro', *obrigatorias} - {
        c.title for c in sheet.columns}
    if faltantes:
        raise ValueError('Colunas ausentes: ' + ', '.join(sorted(faltantes)))

    def selecionada(dados):
        return (pode_processar(dados, somente_nao_tratados=somente_nao_tratados)
                and (filtro is None or filtro(dados)))

    inicio = datetime.now()
    resumo = Counter()
    sessao = Sessao()
    parar = False

    def encerrar(signum, _frame):
        nonlocal parar
        parar = True
        print(f'[{nome}] Sinal {signum}. Finalizando a linha atual.', flush=True)

    def painel(running):
        if not settings.URL_API_MAPPING_SITE:
            return
        try:
            send_execution_mapping(nome, titulo, resumo['sincronizadas'], inicio, running=running)
        except Exception as exc:
            print(f'[{nome}] Painel indisponível ({type(exc).__name__}).', flush=True)

    base, resto = divmod(len(sheet.rows), total_workers)
    indice = worker_id - 1
    start = indice * base + min(indice, resto)
    end = start + base + int(indice < resto)
    fila = []
    for linha in sheet.rows[start:end]:
        try:
            dados = mapear_linha(sheet, linha)
            caminho = PENDENTES / f'{sheet_id}_{linha.id}.json'
            pendente = caminho.is_file()
            # Uma execução direcionada nunca reenvia resultados fora do filtro.
            if not selecionada(dados) and not (pendente and filtro is None and not somente_nao_tratados):
                continue
            fila.append((linha, caminho))
            categoria = 'não_tratadas' if nao_tratado(dados) else 'novas'
            resumo['envios_pendentes' if pendente else categoria] += 1
        except Exception as exc:
            resumo['falhas'] += 1
            print(f'[{nome}] Linha {linha.row_number} | Leitura inicial: {type(exc).__name__}', flush=True)
    print(f'[{nome}] Selecionadas: {len(fila)} | {dict(resumo)}', flush=True)
    if diagnostico:
        return resumo

    signal.signal(signal.SIGTERM, encerrar)
    signal.signal(signal.SIGINT, encerrar)
    painel(True)
    try:
        for posicao, (linha, caminho) in enumerate(fila, 1):
            if parar:
                break
            prefixo = f'[{nome}] {posicao}/{len(fila)} | Linha {linha.row_number}'
            etapa = 'leitura'
            try:
                if caminho.is_file():
                    # A ação no portal já ocorreu. Reenviar apenas o resultado.
                    etapa = 'reenvio'
                    enviado = sincronizar_pendente(smart, sheet, caminho)
                    resumo['sincronizadas'] += int(enviado)
                    resumo['retomadas' if enviado else 'alteradas'] += 1
                    print(f'{prefixo} | Reenvio: {enviado}', flush=True)
                    continue
                dados = mapear_linha(sheet, smart.Sheets.get_row(sheet.id, linha.id))
                if not selecionada(dados):
                    resumo['alteradas'] += 1
                    print(f'{prefixo} | Já saiu da fila.', flush=True)
                    continue
                etapa = 'tratamento'
                print(f'{prefixo} | Iniciando', flush=True)
                sessao.preparar_proxima_linha()
                updates = tratar(sessao, dados, linha.id, sheet_id, token)
                if not updates:
                    resumo['sem_confirmação'] += 1
                    print(f'{prefixo} | Sem confirmação. Status preservado.', flush=True)
                    continue
                valores = {u['column']: u['value'] for u in updates}
                status = valores['Status']
                if status not in ('Tratado', 'Não Tratado'):
                    raise ValueError('Status não reconhecido.')
                if all((dados.get(c) or '') == (v or '') for c, v in valores.items()):
                    resumo['inalteradas'] += 1
                else:
                    etapa = 'gravação local'
                    caminho = salvar_pendente(sheet_id, linha.id, updates, origem=dados)
                    etapa = 'sincronização'
                    if not sincronizar_pendente(smart, sheet, caminho):
                        resumo['alteradas'] += 1
                        print(f'{prefixo} | Edição preservada.', flush=True)
                        continue
                    resumo['sincronizadas'] += 1
                    painel(True)
                resumo[status] += 1
                print(f'{prefixo} | {status}', flush=True)
            except SemRegra:
                resumo['sem_regra'] += 1
                print(f'{prefixo} | Sem regra para o motivo ou classificação.', flush=True)
            except Exception as exc:
                resumo['falhas'] += 1
                print(f'{prefixo} | Falha em {etapa} ({type(exc).__name__}). Seguindo.', flush=True)
                if etapa == 'tratamento':
                    sessao.fechar()
    finally:
        sessao.fechar()
        painel(False)
        print(f'[{nome}] Ciclo encerrado | {dict(resumo)}', flush=True)
    return resumo


def argumentos(descricao):
    parser = argparse.ArgumentParser(description=descricao)
    parser.add_argument('worker_id', type=int, nargs='?', default=1)
    parser.add_argument('total_workers', type=int, nargs='?', default=1)
    parser.add_argument('--diagnostico', action='store_true',
                        help='Apenas contar as linhas, sem abrir o portal ou atualizar a planilha.')
    parser.add_argument('--somente-nao-tratados', action='store_true',
                        help='Reprocessar apenas linhas com status Não Tratado, sem incluir novas.')
    parser.add_argument('--lote', help='JSON com sheet_id e rows. Restringe a IDs com status Não Tratado.')
    return parser

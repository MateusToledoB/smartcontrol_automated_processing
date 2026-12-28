from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import traceback

import smartsheet

from core.settings import settings
from infrastructure.smartsheet.smartsheet_client import SmartsheetClient
from infrastructure.frontend_mapping.api_mapping_site import send_execution_mapping
from services.temporarios.problema_no_equipamento.horario_contratual_previsto_temp import HorarioContratualPrevistoTemp
from services.temporarios.problema_no_equipamento.informar_horario_realizado_temp import InformarHorarioRealizadoTemp
from services.temporarios.problema_no_equipamento.falta_abono_temp import FaltaAbonoTemp
from services.temporarios.apontamento_impar.apontamento_impar_temp import ApontamentoImparTemp
from services.temporarios.problema_no_equipamento.falta_com_desconto_bh_temp import FaltaDescontoBHTemp
from utils.driver_factory import DriverFactory
from utils.resultado_apontamento import normalizar_resultado_apontamento, normalizar_texto
from utils.selenium_utils import SeleniumUtils
from utils.pesquisa_temporarios import (
    ColaboradorNaoEncontrado, pesquisar_temporario, aguardar_livre,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait


PENDENTES = Path(os.getenv('TEMPORARIOS_PENDING_DIR') or
                 Path(__file__).resolve().parents[1] / 'storage' / 'temporarios_pendentes')


def recusa(motivo):
    return [{'column': 'Status', 'value': 'Não Tratado'},
            {'column': 'Motivo Recusa', 'value': motivo}]


def mapear_linha(sheet, linha):
    colunas = {c.id: c.title for c in sheet.columns}
    return {colunas.get(c.column_id): c.value for c in linha.cells}


def preparar_dados(dados):
    colaborador = str(dados.get('Colaborador') or '')
    cpf = re.sub(r'[.\s]', '', colaborador.split('-', 1)[0].strip())
    if cpf.isdigit():
        cpf = cpf.zfill(11)
    if not re.fullmatch(r'\d{11}', cpf):
        raise ValueError('CPF ausente ou inválido na coluna Colaborador.')
    valor = str(dados.get('Data_do_Registro') or '').strip()
    try:
        data = datetime.strptime(valor, '%Y-%m-%d').strftime('%d/%m/%Y')
    except ValueError as exc:
        raise ValueError('Data_do_Registro ausente ou inválida; esperado AAAA-MM-DD.') from exc
    return cpf, data


def escolher_rota(dados):
    classificacao = str(dados.get('Classificação da Falta')).strip().lower()
    motivo = str(dados.get('Motivo Alteração')).strip().lower()
    if motivo == '02.1 - apontamento ímpar':
        return 'impar'
    if classificacao == 'horário contratual previsto (problema no equipamento)':
        return 'horario'
    if classificacao == 'problema no equipamento - informar horário realizado':
        return 'informar'
    if classificacao in {'abandono', 'atraso', 'falta', 'suspensão', 'integração cliente',
                         'reciclagem', 'liberado pelo cliente'}:
        if motivo == '04.1 - faltas sem justificativa':
            return 'abono'
        if motivo == '09.1 - b.h. negativo':
            return 'bh'
    if classificacao == '02.1 - apontamento ímpar':
        return 'impar'
    return None


def criar_servico(rota, driver, dados, row_id, sheet_id, token, data):
    argumentos = dict(driver=driver, row_id=row_id, sheet_id=sheet_id,
                      token=token, data_registro=data)
    if rota == 'horario':
        return HorarioContratualPrevistoTemp(**argumentos)
    if rota == 'informar':
        intervalo = dados.get('Tempo de Intervalo')
        if intervalo is not None:
            horas, minutos = map(int, intervalo.split(':'))
            intervalo = timedelta(hours=horas, minutes=minutos)
        return InformarHorarioRealizadoTemp(**argumentos,
            entrada=dados.get('Marcação/Entrada'), saida=dados.get('Horário de Saída'),
            intervalo=intervalo)
    if rota in ('abono', 'bh'):
        classe = FaltaAbonoTemp if rota == 'abono' else FaltaDescontoBHTemp
        return classe(**argumentos, classificacao_falta_lancado=dados.get('Classificação da Falta'))
    hora = dados.get('Marcação/Entrada')
    if hora and hora != 'Preencher HC':
        hora = datetime.strptime(hora, '%H:%M').time()
    return ApontamentoImparTemp(**argumentos, hora_informada=hora)


def normalizar_resultado(updates):
    valores = {u['column']: '' if u.get('value') is None else u['value'] for u in (updates or [])}
    if valores.get('Status') not in ('Tratado', 'Não Tratado'):
        return recusa('Serviço não retornou confirmação do resultado. Conferir o ponto antes de repetir.')
    if valores['Status'] == 'Tratado':
        valores['Motivo Recusa'] = ''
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


def tem_recusa_anterior(dados):
    # Também confere o ponto quando alguém já limpou o Status para reenfileirar.
    return nao_tratado(dados) or (dados.get('Status') is None and bool(dados.get('Motivo Recusa')))


def pode_processar(dados, *, apontamento):
    return dados.get('Status') is None or (apontamento and nao_tratado(dados))


def salvar_pendente(sheet_id, row_id, updates, *, reavaliacao=None):
    PENDENTES.mkdir(parents=True, exist_ok=True)
    destino = PENDENTES / f'{sheet_id}_{row_id}.json'
    # Um arquivo por linha permite que workers distintos gravem sem misturar resultados.
    temporario = destino.with_suffix(f'.{os.getpid()}.tmp')
    item = {'sheet_id': sheet_id, 'row_id': row_id, 'updates': updates}
    if reavaliacao is not None:
        item['reavaliacao'] = _assinatura_apontamento(reavaliacao)
    temporario.write_text(json.dumps(item, ensure_ascii=False), encoding='utf-8')
    os.replace(temporario, destino)
    return destino


def sincronizar_pendente(smart, sheet, caminho):
    item = json.loads(caminho.read_text(encoding='utf-8'))
    if str(item['sheet_id']) != str(sheet.id):
        raise ValueError('Resultado pendente pertence a outra planilha.')
    coluna_ids = {c.title: c.id for c in sheet.columns}
    atual = smart.Sheets.get_row(sheet.id, item['row_id'])
    dados = mapear_linha(sheet, atual)
    # Uma reavaliação só pode atualizar a mesma recusa que originou a tentativa.
    # Arquivos antigos e linhas novas continuam exigindo Status vazio.
    anterior = item.get('reavaliacao')
    if anterior:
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


def enviar_painel(total, inicio, running):
    if not settings.URL_API_MAPPING_SITE:
        return
    try:
        send_execution_mapping('temporarios', 'Temporarios', total, inicio, running=running)
    except Exception:
        print('[dispatcher_temp] Falha no painel; processamento do ponto não foi interrompido.')
        traceback.print_exc()


class SmartsheetDispatcher:
    @staticmethod
    def main(worker_id: int, total_workers: int = 1):
        if total_workers < 1 or worker_id < 1 or worker_id > total_workers:
            raise ValueError('worker_id deve estar entre 1 e total_workers.')
        stop_requested = False

        def encerrar(signum, _frame):
            nonlocal stop_requested
            stop_requested = True
            print(f'[dispatcher_temp] Sinal {signum}; finalizando a linha atual.')

        signal.signal(signal.SIGTERM, encerrar)
        signal.signal(signal.SIGINT, encerrar)
        sheet, _, token, sheet_id, smart = SmartsheetClient.setup_smartsheet(settings.SHEET_ID_TEMPORARIOS)
        smart.errors_as_exceptions(True)
        obrigatorias = {'Status', 'Motivo Recusa', 'Colaborador', 'Data_do_Registro'}
        faltantes = obrigatorias - {c.title for c in sheet.columns}
        if faltantes:
            raise ValueError('Colunas ausentes: ' + ', '.join(sorted(faltantes)))
        total = 0
        base, resto = divmod(len(sheet.rows), total_workers)
        indice = worker_id - 1
        start = indice * base + min(indice, resto)
        end = start + base + int(indice < resto)
        # Cada worker retoma somente as linhas de sua partição atual.
        retomadas = set()
        for linha in sheet.rows[start:end]:
            caminho = PENDENTES / f'{sheet_id}_{linha.id}.json'
            if caminho.is_file():
                total += int(sincronizar_pendente(smart, sheet, caminho))
                retomadas.add(linha.id)
        inicio = datetime.now()
        enviar_painel(total, inicio, True)
        driver = None
        precisa_reiniciar = False
        login_confirmado = False
        try:
            for linha in sheet.rows[start:end]:
                if stop_requested:
                    break
                dados = mapear_linha(sheet, linha)
                if linha.id in retomadas or not pode_processar(
                        dados, apontamento=escolher_rota(dados) == 'impar'):
                    continue
                # Revalida status: o retrato inicial pode ter mudado após replay/manual.
                atual = smart.Sheets.get_row(sheet.id, linha.id)
                dados = mapear_linha(sheet, atual)
                rota = escolher_rota(dados)
                if not pode_processar(dados, apontamento=rota == 'impar'):
                    continue
                reavaliacao = dados if rota == 'impar' and tem_recusa_anterior(dados) else None
                fase = 'validacao'
                updates = []
                try:
                    cpf, data = preparar_dados(dados)
                    print(f'[dispatcher_temp] Linha {linha.row_number} | Data {data} | Rota {rota}')
                    if rota is None:
                        updates = recusa('Classificação ou motivo não atendido pelo robô de Temporários.')
                    else:
                        # Valida entradas antes de qualquer ação de tratamento.
                        servico = criar_servico(rota, driver, dados, linha.id, sheet_id, token, data)
                        fase = 'pesquisa'
                        if driver is None:
                            driver = DriverFactory.create_browser_driver()
                            SeleniumUtils.login_motus(driver, settings.USER_MOTUS, settings.PASSWORD_MOTUS)
                            WebDriverWait(driver, 30).until(EC.element_to_be_clickable(
                                (By.XPATH, "//*[normalize-space(text())='Ponto']")))
                            url_reinicio = driver.current_url
                            login_confirmado = True
                        elif precisa_reiniciar:
                            driver.switch_to.default_content()
                            driver.get(url_reinicio)
                            aguardar_livre(driver)
                        precisa_reiniciar = True
                        pesquisar_temporario(driver, cpf, data)
                        fase = 'tratamento'
                        # Somente o driver mudou desde a validação inicial dos argumentos.
                        servico.driver = driver
                        if rota == 'impar':
                            updates = normalizar_resultado_apontamento(
                                servico.adjust(reavaliar=reavaliacao is not None))
                        else:
                            updates = normalizar_resultado(servico.adjust())
                except ColaboradorNaoEncontrado as exc:
                    updates = recusa(str(exc))
                except ValueError as exc:
                    traceback.print_exc()
                    if fase == 'validacao':
                        updates = recusa('Dados inválidos no Smartsheet: ' + str(exc))
                    else:
                        updates = recusa(f'Falha na etapa de {fase}: ValueError. Tratamento não confirmado; conferir o ponto antes de repetir.')
                except Exception as exc:
                    traceback.print_exc()
                    complemento = ('Tratamento não confirmado; conferir o ponto antes de repetir.'
                                   if fase == 'tratamento' else 'Nenhum tratamento iniciado nesta tentativa.')
                    updates = recusa(f'Falha na etapa de {fase}: {type(exc).__name__}. {complemento}')
                print(f'[dispatcher_temp] Linha {linha.row_number} | Resultado: {updates}')
                # Fora do try da linha: falha de sincronização para o ciclo sem refazer o ponto.
                caminho = salvar_pendente(sheet_id, linha.id, updates, reavaliacao=reavaliacao)
                total += int(sincronizar_pendente(smart, sheet, caminho))
                enviar_painel(total, inicio, True)
                if driver is not None and not login_confirmado:
                    print('[dispatcher_temp] Login não confirmado. Ciclo encerrado para não recusar as demais linhas por falha de acesso.')
                    break
        finally:
            if driver is not None:
                try:
                    driver.quit()
                except Exception:
                    traceback.print_exc()
            enviar_painel(total, inicio, False)
            print(f'[dispatcher_temp] Ciclo encerrado: {total} resultados sincronizados.')


if __name__ == '__main__':
    import sys
    SmartsheetDispatcher.main(int(sys.argv[1]) if len(sys.argv) > 1 else 1,
                             int(sys.argv[2]) if len(sys.argv) > 2 else 1)

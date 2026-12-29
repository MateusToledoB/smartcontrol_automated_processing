"""Apontamento ímpar (02.1)."""
from datetime import datetime
import re

from core.settings import settings
from orchestrators.processamento import (
    SemRegra, argumentos, conectar, data_registro, nao_tratado, pode_processar, processar_lote,
    recusa, tem_recusa_anterior,
)
from services.apontamento_impar.apontamento_impar import ApontamentoImpar
from utils.resultado_apontamento import normalizar_resultado_apontamento, normalizar_texto


def falha_data_sem_salvar(dados):
    motivo = str(dados.get('Motivo Recusa') or '').strip()
    return (nao_tratado(dados)
            and motivo.startswith('02.1 - Falha em seleção da data da jornada (')
            and motivo.endswith('). Nenhum salvamento de marcação iniciado.'))


def elegivel(dados, *, repetir_falhas_data=False):
    if normalizar_texto(dados.get('Motivo Alteração')).casefold() != '02.1 - apontamento ímpar':
        return False
    if repetir_falhas_data:
        return falha_data_sem_salvar(dados)
    return pode_processar(dados)


def validar_hora(valor):
    if valor is None or valor == '' or valor == 'Preencher HC':
        return valor
    texto = str(valor).strip()
    if not re.fullmatch(r'(?:[01]?\d|2[0-3]):[0-5]\d', texto):
        raise ValueError('Marcação/Entrada deve conter horário HH:MM ou Preencher HC.')
    return datetime.strptime(texto, '%H:%M').time()


def tratar(sessao, dados, row_id, sheet_id, token):
    if not elegivel(dados):
        raise SemRegra
    try:
        hora = validar_hora(dados.get('Marcação/Entrada'))
        data = data_registro(dados)
    except ValueError as exc:
        return recusa('Dados inválidos no Smartsheet: ' + str(exc))
    servico = ApontamentoImpar(
        driver=sessao.abrir(dados), row_id=row_id, sheet_id=sheet_id, token=token,
        data_registro=data, hora_informada=hora, gerente_regional=dados.get('Gerente_Regional'))
    return normalizar_resultado_apontamento(servico.adjust(reavaliar=tem_recusa_anterior(dados)))


class SmartsheetDispatcher:
    @staticmethod
    def main(worker_id: int, total_workers: int = 1, *, diagnostico=False,
             repetir_falhas_data=False, lote=None, somente_nao_tratados=False):
        return processar_lote(
            conectar(settings.SHEET_ID_APONTAMENTO_IMPAR, lote),
            worker_id, total_workers, nome='apontamento_impar', titulo='Apontamento impar',
            obrigatorias={'Motivo Alteração', 'Marcação/Entrada', 'Link1'}, tratar=tratar,
            diagnostico=diagnostico, somente_nao_tratados=somente_nao_tratados or lote is not None,
            filtro=(lambda d: elegivel(d, repetir_falhas_data=True)) if repetir_falhas_data else None)


if __name__ == '__main__':
    parser = argumentos(__doc__)
    parser.add_argument('--repetir-falhas-data', action='store_true',
                        help='Somente falhas na seleção da data sem início de salvamento.')
    SmartsheetDispatcher.main(**vars(parser.parse_args()))

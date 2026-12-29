"""Revisão pontual das recusas genéricas do 04.1. Sem --executar, apenas conta."""
import argparse

from orchestrators.processamento import nao_tratado
from orchestrators.smartsheet_dispatcher_pe import SmartsheetDispatcher
from utils.resultado_apontamento import normalizar_texto


def erro_041(dados):
    return (
        nao_tratado(dados)
        and normalizar_texto(dados.get('Motivo Alteração')).casefold() == '04.1 - faltas sem justificativa'
        and normalizar_texto(dados.get('Motivo Recusa')).casefold() == 'erro não mapeado'
    )


def main(*, executar=False):
    return SmartsheetDispatcher.main(1, diagnostico=not executar, filtro=erro_041)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--executar', action='store_true', help='Reabrir as jornadas e processar as recusas.')
    main(**vars(parser.parse_args()))

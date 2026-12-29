from core.settings import settings
from orchestrators.processamento import (
    SemRegra, argumentos, conectar, data_registro, normalizar_resultado, processar_lote,
)
from services.classificacao_he.posto_vago_service import PostoVago


def tratar(sessao, dados, row_id, sheet_id, token):
    if str(dados.get('Classificação da H.E.')).strip().casefold() != 'posto vago':
        raise SemRegra
    data = data_registro(dados)
    mrh = dados.get('N° MRH')
    cr = dados.get('CR Cobertura')
    id_mrh = str(int(float(mrh))) if mrh is not None else None
    servico = PostoVago(
        driver=sessao.abrir(dados), row_id=row_id, sheet_id=sheet_id, token=token,
        data_registro=data, id_mrh=id_mrh, cr_cobertura=str(cr)[:5] if cr is not None else None)
    return normalizar_resultado(servico.adjust())


class SmartsheetDispatcher:
    @staticmethod
    def main(worker_id: int, total_workers: int = 1, *, diagnostico=False, lote=None, somente_nao_tratados=False):
        return processar_lote(
            conectar(settings.SHEET_ID_CLASSIFICACAO_HE, lote),
            worker_id, total_workers, nome='classificacao_he', titulo='Classificacao posto vago',
            obrigatorias={'Link1', 'Classificação da H.E.', 'N° MRH', 'CR Cobertura'}, tratar=tratar,
            diagnostico=diagnostico, somente_nao_tratados=somente_nao_tratados or lote is not None)


if __name__ == '__main__':
    parser = argumentos('Classificação de horas extras.')
    SmartsheetDispatcher.main(**vars(parser.parse_args()))

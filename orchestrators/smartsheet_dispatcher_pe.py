from datetime import timedelta
from functools import lru_cache

from core.settings import settings
from infrastructure.smartsheet.smartsheet_client import SmartsheetClient
from orchestrators.processamento import (
    SemRegra, argumentos, conectar, data_registro, normalizar_resultado, processar_lote, recusa,
)
from services.problema_no_equipamento.horario_contratual_previsto import HorarioContratualPrevisto
from services.problema_no_equipamento.informar_horario_realizado import InformarHorarioRealizado
from services.problema_no_equipamento.falta_abono import FaltaAbono, TIMEOUT_ABERTURA
from services.problema_no_equipamento.falta_com_desconto_bh import FaltaDescontoBH
from utils.resultado_apontamento import normalizar_texto


MOTIVOS_ABONO = {
    "04.1 - faltas sem justificativa",
    "04.3 - atrasos sem justificativa",
    "aprendiz - dia de curso",
}


class SmartsheetDispatcher:

    CLASSIFICACAO_FALTA_CORRECOES = {
        "Integra����o Cliente": "Integração Cliente",
        "Suspens��o": "Suspensão",
        "Hor��rio contratual Previsto (Problema no Equipamento)": "Horário contratual Previsto (Problema no Equipamento)",
        "Problema no equipamento - Informar hor��rio realizado": "Problema no equipamento - Informar horário realizado",
    }

    @staticmethod
    def corrigir_classificacao_falta(valor):
        if valor is None:
            return None

        # Remove espaços duplicados/triplos
        valor = " ".join(str(valor).split())

        corrigido = SmartsheetDispatcher.CLASSIFICACAO_FALTA_CORRECOES.get(valor, valor)

        if corrigido != valor:
            print(
                f"[dispatcher_pe] Classificação corrigida: "
                f"{valor!r} -> {corrigido!r}"
            )

        return corrigido

    @staticmethod
    def main(worker_id: int, total_workers: int = 1, *, diagnostico=False,
             lote=None, somente_nao_tratados=False, filtro=None):
        # Só rotas de abono e banco precisam da planilha de autorizações.
        @lru_cache(maxsize=1)
        def autorizacoes():
            if not settings.SHEET_ID_EXCECOES_VALIDAS:
                raise ValueError('Configure SHEET_ID_EXCECOES_VALIDAS.')
            df = SmartsheetClient.return_df_crs()
            if not {'CR', 'Hora Justificada Empresa', 'Dia Justificado Empresa'} <= set(df.columns):
                raise ValueError('Colunas de autorização de CR ausentes.')
            return df

        def tratar(sessao, dados, row_id, sheet_id, token):
            classificacao = SmartsheetDispatcher.corrigir_classificacao_falta(
                dados.get('Classificação da Falta'))
            classe = normalizar_texto(classificacao).casefold()
            motivo = normalizar_texto(dados.get('Motivo Alteração')).casefold()
            kwargs = dict(row_id=row_id, sheet_id=sheet_id, token=token,
                          data_registro=data_registro(dados))
            conferencia = False
            if classe == 'horário contratual previsto (problema no equipamento)':
                servico = HorarioContratualPrevisto
            elif classe == 'problema no equipamento - informar horário realizado':
                servico = InformarHorarioRealizado
                intervalo = dados.get('Tempo de Intervalo')
                if intervalo is not None:
                    try:
                        horas, minutos = map(int, str(intervalo).split(':'))
                        if horas < 0 or not 0 <= minutos < 60:
                            raise ValueError
                        intervalo = timedelta(hours=horas, minutes=minutos)
                    except (ValueError, OverflowError):
                        return recusa('Tempo de Intervalo inválido. Esperado HH:MM.')
                kwargs.update(entrada=dados.get('Marcação/Entrada'),
                              saida=dados.get('Horário de Saída'), intervalo=intervalo)
            elif classe in FaltaAbono.dict_classificacao_fata:
                if motivo in MOTIVOS_ABONO:
                    servico = FaltaAbono
                    kwargs['gerente_regional'] = dados.get('Gerente_Regional')
                    conferencia = normalizar_texto(dados.get('Motivo Recusa')) == TIMEOUT_ABERTURA
                elif motivo == '09.1 - b.h. negativo' and classificacao in FaltaDescontoBH.dict_classificacao_fata:
                    servico = FaltaDescontoBH
                else:
                    raise SemRegra
                cr = dados.get('CR')
                kwargs.update(classificacao_falta_lancado=classificacao,
                              cr_number=str(cr).strip()[:5].zfill(5) if cr else None,
                              df_cr=None if conferencia else autorizacoes(),
                              observacao=dados.get('Observação') or 'Sem justificativa')
            else:
                raise SemRegra
            ajuste = servico(driver=sessao.abrir(dados), **kwargs)
            if conferencia:
                # Não relançar abonos após timeout. Manter a recusa sem confirmação.
                return ajuste.conferir_timeout_abertura()
            return normalizar_resultado(ajuste.adjust())

        return processar_lote(
            conectar(settings.SHEET_ID_PROBLEMA_NO_EQUIPAMENTO, lote),
            worker_id, total_workers, nome='problema_no_equipamento', titulo='Problema no equipamento',
            obrigatorias={'Link1', 'Classificação da Falta', 'Motivo Alteração'}, tratar=tratar,
            diagnostico=diagnostico, somente_nao_tratados=somente_nao_tratados or lote is not None, filtro=filtro)


if __name__ == '__main__':
    parser = argumentos('Problema no equipamento.')
    SmartsheetDispatcher.main(**vars(parser.parse_args()))

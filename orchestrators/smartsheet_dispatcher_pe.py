from datetime import datetime, timedelta
import time
import signal

from selenium.common.exceptions import WebDriverException

from core.settings import settings
from infrastructure.smartsheet.smartsheet_client import SmartsheetClient
from infrastructure.frontend_mapping.api_mapping_site import send_execution_mapping
from services.problema_no_equipamento.horario_contratual_previsto import HorarioContratualPrevisto
from services.problema_no_equipamento.informar_horario_realizado import InformarHorarioRealizado
from services.problema_no_equipamento.falta_abono import FaltaAbono, TIMEOUT_ABERTURA
from services.problema_no_equipamento.falta_com_desconto_bh import FaltaDescontoBH
from utils.driver_factory import DriverFactory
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
    def main(worker_id: int, total_workers: int = 1):
        stop_requested = False

        def _handle_shutdown(signum, _frame):
            nonlocal stop_requested
            stop_requested = True
            print(f"[dispatcher_pe] Sinal {signum} recebido. Encerrando com flush pendente...")

        signal.signal(signal.SIGTERM, _handle_shutdown)
        signal.signal(signal.SIGINT, _handle_shutdown)

        sheet, _, token, sheet_id, _ = SmartsheetClient.setup_smartsheet(
            settings.SHEET_ID_PROBLEMA_NO_EQUIPAMENTO
        )

        nome_coluna_para_indice = {
            coluna.title: index
            for index, coluna in enumerate(sheet.columns)
        }

        df_cr = SmartsheetClient.return_df_crs()

        if worker_id < 1 or worker_id > total_workers:
            raise ValueError(f"worker_id deve estar entre 1 e {total_workers}")

        total = len(sheet.rows)
        base, resto = divmod(total, total_workers)
        indice_worker = worker_id - 1
        start = indice_worker * base + min(indice_worker, resto)
        end = start + base + (1 if indice_worker < resto else 0)

        bloco_linhas = sheet.rows[start:end]

        driver = DriverFactory.create_browser_driver()
        batch_size = 50
        execution_start_time = datetime.now()

        send_execution_mapping(
            "problema_no_equipamento",
            "Problema no equipamento",
            0,
            execution_start_time,
            running=True
        )

        all_updates = []
        batch_start_time = datetime.now()

        try:
            for linha in bloco_linhas:
                updates = []

                if stop_requested:
                    print(
                        "[dispatcher_pe] Interrupcao solicitada, "
                        "finalizando loop para aplicar update_bulk."
                    )
                    break

                dados_celulas = {
                    coluna.title: linha.cells[
                        nome_coluna_para_indice[coluna.title]
                    ].value
                    for coluna in sheet.columns
                    if coluna.title in nome_coluna_para_indice
                }

                data_registro_str = dados_celulas.get("Data_do_Registro", None)
                data_registro_EUA = datetime.strptime(data_registro_str, "%Y-%m-%d")
                data_registro = data_registro_EUA.strftime("%d/%m/%Y")

                link1_ponto = dados_celulas.get("Link1", None)
                status = dados_celulas.get("Status", None)
                motivo_recusa = dados_celulas.get("Motivo Recusa", None)
                colaborador = dados_celulas.get("Colaborador", None)
                entrada = dados_celulas.get("Marcação/Entrada", None)
                saida = dados_celulas.get("Horário de Saída", None)
                intervalo = dados_celulas.get("Tempo de Intervalo", None)

                cpf = colaborador.split("-")[0].strip() if colaborador and "-" in colaborador else None
                cpf = str(cpf).zfill(11) if cpf is not None else None

                motivo_alteracao = dados_celulas.get("Motivo Alteração", None)
                motivo_alteracao_normalizado = str(motivo_alteracao).strip().lower()

                if intervalo is not None:
                    horas, minutos = map(int, intervalo.split(":"))
                    intervalo = timedelta(hours=horas, minutes=minutos)

                # CORREÇÃO NOVA
                classificacao = dados_celulas.get("Classificação da Falta", None)
                classificacao = SmartsheetDispatcher.corrigir_classificacao_falta(
                    classificacao
                )

                cr = dados_celulas.get("CR", None)
                cr_number = str(cr).strip()[:5].zfill(5) if cr else None

                observacao = dados_celulas.get("Observação", None)
                observacao = "Sem justificativa" if observacao is None else observacao

                gerente_regional = dados_celulas.get("Gerente_Regional", None)
                row_id = linha.id
                linha_numero = linha.row_number

                reavaliar_timeout = (
                    (status is None or normalizar_texto(status).casefold() in {"não tratado", "nao tratado"})
                    and normalizar_texto(motivo_recusa) == TIMEOUT_ABERTURA
                    and motivo_alteracao_normalizado in MOTIVOS_ABONO
                    and str(classificacao).casefold() in FaltaAbono.dict_classificacao_fata
                )
                if status is None or reavaliar_timeout:
                    print(
                        f"linha {linha_numero} - "
                        f"Colaborador: {colaborador} - "
                        f"Data: {data_registro} "
                        f"Classificação: {classificacao}"
                    )

                    if reavaliar_timeout:
                        if "Link1" not in nome_coluna_para_indice:
                            continue
                        valores_esperados = {
                            campo: SmartsheetClient.valor_ou_link(linha.cells[nome_coluna_para_indice[campo]])
                            for campo in ("Status", "Motivo Recusa", "Data_do_Registro", "Colaborador",
                                          "Motivo Alteração", "Classificação da Falta", "Link1")
                            if campo in nome_coluna_para_indice
                        }
                        link1_ponto = valores_esperados["Link1"]
                        if not isinstance(link1_ponto, str) or not link1_ponto.startswith("https://"):
                            continue
                        try:
                            driver.get(link1_ponto)
                        except WebDriverException as exc:
                            print(f"[dispatcher_pe] Linha {linha_numero} | Falha na consulta: {type(exc).__name__}")
                            continue
                    else:
                        driver.get(link1_ponto)

                    match str(classificacao).strip().lower():

                        case "horário contratual previsto (problema no equipamento)":
                            service = HorarioContratualPrevisto(
                                driver=driver,
                                row_id=row_id,
                                sheet_id=sheet_id,
                                token=token,
                                data_registro=data_registro,
                            )
                            updates = service.adjust()

                        case "problema no equipamento - informar horário realizado":
                            service = InformarHorarioRealizado(
                                driver=driver,
                                row_id=row_id,
                                sheet_id=sheet_id,
                                token=token,
                                data_registro=data_registro,
                                entrada=entrada,
                                saida=saida,
                                intervalo=intervalo,
                            )
                            updates = service.adjust()

                        case (
                            "abandono"
                            | "atraso"
                            | "falta"
                            | "suspensão"
                            | "integração cliente"
                            | "reciclagem"
                            | "liberado pelo cliente"
                            | "capacitação teórica"
                        ):
                            if motivo_alteracao_normalizado in MOTIVOS_ABONO:
                                service = FaltaAbono(
                                    driver=driver,
                                    row_id=row_id,
                                    sheet_id=sheet_id,
                                    token=token,
                                    data_registro=data_registro,
                                    classificacao_falta_lancado=classificacao,
                                    cr_number=cr_number,
                                    df_cr=df_cr,
                                    observacao=observacao,
                                    gerente_regional=gerente_regional
                                )
                                if reavaliar_timeout:
                                    updates = service.conferir_timeout_abertura()
                                else:
                                    updates = service.adjust()

                            elif motivo_alteracao_normalizado == "09.1 - b.h. negativo":
                                service = FaltaDescontoBH(
                                    driver=driver,
                                    row_id=row_id,
                                    sheet_id=sheet_id,
                                    token=token,
                                    data_registro=data_registro,
                                    classificacao_falta_lancado=classificacao,
                                    cr_number=cr_number,
                                    df_cr=df_cr,
                                    observacao=observacao
                                )
                                updates = service.adjust()

                    if updates:
                        item = {"row_id": row_id, "updates": updates}
                        if reavaliar_timeout:
                            item["valores_esperados"] = valores_esperados
                        all_updates.append(item)

                        if len(all_updates) >= batch_size:
                            batch_count = len(all_updates)

                            try:
                                SmartsheetClient.update_bulk(
                                    all_updates,
                                    settings.SHEET_ID_PROBLEMA_NO_EQUIPAMENTO
                                )
                            finally:
                                send_execution_mapping(
                                    "problema_no_equipamento",
                                    "Problema no equipamento",
                                    batch_count,
                                    batch_start_time,
                                    running=True
                                )

                                all_updates.clear()
                                batch_start_time = datetime.now()

        except Exception as e:
            print(f"erro: {e}")

        finally:
            driver.quit()

            if all_updates:
                final_count = len(all_updates)

                try:
                    SmartsheetClient.update_bulk(
                        all_updates,
                        settings.SHEET_ID_PROBLEMA_NO_EQUIPAMENTO
                    )
                finally:
                    send_execution_mapping(
                        "problema_no_equipamento",
                        "Problema no equipamento",
                        final_count,
                        batch_start_time,
                        running=False
                    )

            else:
                print(
                    "[dispatcher_pe] Nenhum update pendente; "
                    "enviando status para API com 0 linhas."
                )

                send_execution_mapping(
                    "problema_no_equipamento",
                    "Problema no equipamento",
                    0,
                    execution_start_time,
                    running=False
                )


if __name__ == "__main__":
    import sys

    total_workers = int(sys.argv[2]) if len(sys.argv) > 2 else 1

    SmartsheetDispatcher.main(
        int(sys.argv[1]),
        total_workers
    )

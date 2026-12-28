"""Mensagens e confirmação do 02.1. Não executa nem repete salvamentos."""

from datetime import datetime, time, timedelta

NOTIFICACAO = '//*[@id="top_pad_div"]/div/div/div[1]/span'


def normalizar_texto(valor):
    texto = " ".join(str(valor or "").split())
    # Corrige UTF-8 interpretado como Latin-1/Windows-1252 (até duas vezes).
    for _ in range(2):
        if not any(marca in texto for marca in ("Ã", "Â", "â")):
            break
        for codec in ("latin-1", "cp1252"):
            try:
                corrigido = texto.encode(codec).decode("utf-8")
            except (UnicodeEncodeError, UnicodeDecodeError):
                continue
            texto = corrigido
            break
        else:
            break
    return texto


def recusa_apontamento(motivo):
    return [{"column": "Status", "value": "Não Tratado"},
            {"column": "Motivo Recusa", "value": motivo}]


def conferir_batidas(driver, total, data_jornada, *, nova=None, hora_informada=None):
    """Relê a jornada no portal antes de reenviar ou confirmar um ajuste recusado."""
    from selenium.webdriver.common.by import By

    jornadas = driver.find_elements(By.ID, "data_jornada")
    if jornadas and jornadas[0].get_attribute("value") != data_jornada:
        return recusa_apontamento("02.1 - A data aberta no portal difere da jornada solicitada.")
    tabela = driver.find_element(By.XPATH, '//*[@id="marcacoes_jornada_div"]/table/tbody')
    linhas = tabela.find_elements(By.TAG_NAME, "tr")
    if len(linhas) != total + 5:
        return recusa_apontamento("02.1 - As batidas mudaram durante a conferência. Verificar o ponto.")

    inicio = datetime.strptime(data_jornada, "%d/%m/%Y").date()
    batidas = set()
    for linha in linhas[1:total + 1]:
        data = linha.find_element(By.XPATH, "./td[2]").get_attribute("innerText").strip()
        hora = linha.find_element(By.XPATH, "./td[3]").get_attribute("innerText").strip()
        dia = datetime.strptime(data, "%d/%m/%Y").date()
        if dia not in (inicio, inicio + timedelta(days=1)):
            return recusa_apontamento("02.1 - Batida fora das datas da jornada. Verificar o ponto.")
        batidas.add((dia, time.fromisoformat(hora).strftime("%H:%M")))
    if nova is not None:
        data, hora = nova
        if (datetime.strptime(data, "%d/%m/%Y").date(), hora[:5]) in batidas:
            return recusa_apontamento(
                f"02.1 - Marcação de {data} às {hora[:5]} já registrada. A jornada continua ímpar.")
    elif isinstance(hora_informada, time) and not any(
            hora == hora_informada.strftime("%H:%M") for _, hora in batidas):
        return recusa_apontamento(
            f"02.1 - Jornada com {total} batidas, mas o horário informado não foi encontrado.")
    return None


def normalizar_resultado_apontamento(updates):
    """Preserva o motivo do 02.1 mesmo se o serviço omitir o status."""
    valores = {u["column"]: normalizar_texto(u.get("value"))
               for u in (updates or []) if isinstance(u, dict) and "column" in u}
    status = valores.get("Status", "")
    if status == "Tratado":
        return [{"column": "Status", "value": "Tratado"},
                {"column": "Motivo Recusa", "value": ""}]

    motivo = valores.get("Motivo Recusa")
    if motivo:
        return recusa_apontamento(motivo)

    if not updates:
        detalhe = "O robô não retornou o resultado do ajuste."
    elif not status:
        detalhe = "O robô não informou o status do ajuste."
    elif status.casefold() == "não tratado":
        detalhe = "O robô recusou o ajuste sem informar o motivo."
    else:
        detalhe = f"Status do ajuste não reconhecido ({status})."
    return recusa_apontamento(f"02.1 - {detalhe} Conferir o ponto antes de repetir.")


def falha_apontamento(fase, tipo, salvamento_iniciado):
    if salvamento_iniciado and fase == "confirmação do salvamento" and tipo == "TimeoutException":
        return recusa_apontamento(
            "02.1 - Tempo esgotado ao aguardar a resposta do portal após clicar em Salvar. "
            "Conferir o ponto antes de repetir."
        )
    complemento = ("Conferir o ponto antes de repetir." if salvamento_iniciado
                   else "Nenhum salvamento de marcação iniciado.")
    return recusa_apontamento(f"02.1 - Falha em {fase} ({tipo}). {complemento}")


def notificacoes_visiveis(driver):
    from selenium.webdriver.common.by import By
    from selenium.common.exceptions import StaleElementReferenceException
    resultado = set()
    for elemento in driver.find_elements(By.XPATH, NOTIFICACAO):
        try:
            if elemento.is_displayed():
                texto = normalizar_texto(elemento.get_attribute("innerText"))
                if texto:
                    resultado.add((elemento.id, texto))
        except StaleElementReferenceException:
            continue
    return resultado


def aguardar_notificacao(driver, anteriores, timeout=60):
    """Espera mensagem nova e não vazia; não aceita confirmação antiga."""
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.common.exceptions import StaleElementReferenceException

    def nova(d):
        mensagens = notificacoes_visiveis(d) - anteriores
        textos = {texto for _, texto in mensagens}
        return next(iter(textos)) if len(textos) == 1 else False

    return WebDriverWait(driver, timeout, poll_frequency=0.25,
                         ignored_exceptions=(StaleElementReferenceException,)).until(
        nova, "Nenhuma notificação nova e inequívoca após salvar a marcação.")

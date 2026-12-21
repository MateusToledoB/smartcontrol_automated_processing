"""Mensagens e confirmação do 02.1. Não executa nem repete salvamentos."""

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


def falha_apontamento(fase, tipo, salvamento_iniciado):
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

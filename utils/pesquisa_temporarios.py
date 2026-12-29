"""Pesquisa de Temporários: sincronização da tela, sem salvar tratamentos."""
import time

from selenium.common.exceptions import (
    ElementClickInterceptedException, NoSuchElementException,
    NoSuchFrameException, StaleElementReferenceException, WebDriverException,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait


class ColaboradorNaoEncontrado(RuntimeError):
    pass


class PontoFechado(WebDriverException):
    """A tabela de ponto está bloqueada para edição."""


MENSAGEM_NAO_ENCONTRADO = (
    "Colaborador não encontrado com os filtros da pesquisa. "
    "Verificar CPF, status cadastral e acesso do usuário."
)


def aguardar_livre(driver, timeout=30):
    """Espera o debounce do CPF, as consultas AJAX e a camada Aguarde."""
    def livre(d):
        return d.execute_script("""
            // A troca de jornada também ativa o bloqueio da página que contém
            // o editor. O campo pode já ter mudado com a tabela ainda antiga.
            const ocupado = doc => [...doc.querySelectorAll('#sc-loading-div.is-active')]
                .some(e => e.getClientRects().length > 0);
            let bloqueado = ocupado(document);
            if (window.parent !== window) {
                try {
                    bloqueado ||= ocupado(window.parent.document);
                } catch (erro) {
                    if (erro.name !== 'SecurityError') throw erro;
                }
            }
            const debounce = Number(window.countdown_numbercolaborador_id || 0);
            const jq = window.$j || window.jQuery;
            return document.readyState !== 'loading' && !bloqueado &&
                debounce <= 0 && (!jq || Number(jq.active || 0) === 0);
        """)
    WebDriverWait(driver, timeout).until(livre)


def selecionar_data_jornada(driver, data):
    """Seleciona a jornada no editor do ponto sem clicar sob o calendário."""
    espera = WebDriverWait(driver, 30)
    campo = (By.ID, 'data_jornada')
    carregando = (By.XPATH, "//*[@data-text='Aguarde...']")
    espera.until(EC.invisibility_of_element_located(carregando))
    aguardar_livre(driver)
    entrada = espera.until(EC.element_to_be_clickable(campo))
    driver.execute_script("""
        const campo = arguments[0];
        campo.focus();
        campo.value = arguments[1];
    """, entrada, data)
    entrada.send_keys(Keys.TAB)
    time.sleep(2)
    espera.until(EC.invisibility_of_element_located(carregando))
    aguardar_livre(driver)
    if espera.until(EC.visibility_of_element_located(campo)).get_attribute('value') != data:
        raise ValueError("O portal não manteve a data da jornada solicitada.")


def clicar(driver, xpath, javascript=False, timeout=30):
    """Reobtém o elemento em até três tentativas; somente cliques de pesquisa."""
    for tentativa in range(3):
        try:
            aguardar_livre(driver, timeout)
            elemento = WebDriverWait(driver, timeout).until(
                EC.element_to_be_clickable((By.XPATH, xpath)))
            if javascript:
                driver.execute_script("arguments[0].click();", elemento)
            else:
                elemento.click()
            return
        except (StaleElementReferenceException, ElementClickInterceptedException):
            if tentativa == 2:
                raise


def preencher(driver, xpath, valor, javascript=False, timeout=30):
    for tentativa in range(3):
        try:
            aguardar_livre(driver, timeout)
            elemento = WebDriverWait(driver, timeout).until(
                EC.element_to_be_clickable((By.XPATH, xpath)))
            if javascript:
                driver.execute_script("arguments[0].value = arguments[1];", elemento, valor)
            else:
                elemento.clear()
                elemento.send_keys(valor)
            return
        except StaleElementReferenceException:
            if tentativa == 2:
                raise


def aguardar_resultado(driver, timeout=45):
    def consultar(d):
        d.switch_to.default_content()
        try:
            frames = d.find_elements(By.CSS_SELECTOR,
                "iframe[src*='/FolhaPonto/tratamentoFuncionarios/']")
            for frame in frames:
                d.switch_to.frame(frame)
                try:
                    texto = d.find_element(By.TAG_NAME, 'body').text.casefold()
                    if 'nenhum colaborador corresponde aos filtros de pesquisa selecionados' in texto:
                        return 'nao_encontrado'
                    elementos = d.find_elements(By.CSS_SELECTOR, '#massa_button, #scroll_table_1')
                    if any(e.is_displayed() for e in elementos):
                        return 'encontrado'
                finally:
                    d.switch_to.default_content()
            return False
        except (StaleElementReferenceException, NoSuchElementException, NoSuchFrameException):
            return False
        finally:
            d.switch_to.default_content()

    resultado = WebDriverWait(driver, timeout).until(consultar)
    if resultado == 'nao_encontrado':
        raise ColaboradorNaoEncontrado(MENSAGEM_NAO_ENCONTRADO)
    return resultado


def pesquisar_temporario(driver, cpf, data_registro):
    driver.switch_to.default_content()

    clicar(driver, "//*[normalize-space(text())='Ponto']", javascript=True)

    clicar(driver, "//*[normalize-space(text())='Tratar']", javascript=True)

    preencher(driver, "//*[@id='data_inicial']", data_registro, javascript=True)

    preencher(driver, "//*[@id='data_final']", data_registro, javascript=True)

    # ==========================================
    # STATUS DO COLABORADOR: TODOS
    # ==========================================

    clicar(
        driver,
        "//input[@id='_combo_colaborador_status' and @value='0']"
    )

    aguardar_livre(driver)

    WebDriverWait(driver, 30).until(
        EC.element_located_to_be_selected(
            (By.ID, "_combo_colaborador_status")
        )
    )

    print(
        "[Temporarios] Status do colaborador: TODOS",
        flush=True
    )

    # ==========================================
    # PESQUISA ORIGINAL POR CPF
    # ==========================================

    clicar(driver, "//*[@id='_colaborador_tipo_filtro_Funcionario.Cpf']")

    preencher(driver, "//*[@id='_colaborador_filtro']", cpf)

    aguardar_livre(driver)

    clicar(driver, "//input[@value='Pesquisar']")

    return aguardar_resultado(driver)


def abrir_editor_pe(driver, timeout=60, *, aceitar_link=False):
    """Abre o editor existente na tabela principal ou no frame de resultados.

    Repete apenas a localização/abertura, nunca ações de salvar tratamento.
    Na conferência, aceita também o link Editar da mesma célula se a imagem falhar.
    """
    link = '//*[@id="scroll_table_1"]/tbody/tr[3]/td[1]/a'
    # O cabeçalho fechado e a ausência de editores distinguem o bloqueio
    # da situação em que apenas alguns dias da tabela estão fechados.
    bloqueio = ('//*[@id="scroll_table_1"][not(.//a[@title="Editar"])]'
                '/tbody/tr[2]//span[@title="Fechado"]/img[@src="/smartgps/images/bt_travar_d.png"]')

    def tentar(d):
        try:
            d.switch_to.default_content()
            contextos = [None] + d.find_elements(By.CSS_SELECTOR,
                "iframe[src*='/FolhaPonto/tratamentoFuncionarios/']")
            for frame in contextos:
                d.switch_to.default_content()
                if frame is not None:
                    d.switch_to.frame(frame)
                bloqueado = d.execute_script("""
                    return [...document.querySelectorAll('#sc-loading-div')]
                        .some(e => e.classList.contains('is-active') &&
                            e.getClientRects().length > 0);
                """)
                if bloqueado:
                    continue
                elementos = d.find_elements(By.XPATH, link + '/img')
                if aceitar_link and (not elementos or not elementos[0].is_displayed()):
                    elementos = d.find_elements(By.XPATH, link + '[@title="Editar"]')
                if len(elementos) == 1 and elementos[0].is_displayed() and elementos[0].is_enabled():
                    elementos[0].click()
                    return True
                if not elementos and any(e.is_displayed() for e in d.find_elements(By.XPATH, bloqueio)):
                    raise PontoFechado()
            return False
        except (StaleElementReferenceException, ElementClickInterceptedException,
                NoSuchElementException, NoSuchFrameException):
            return False
        finally:
            d.switch_to.default_content()

    WebDriverWait(driver, timeout).until(tentar,
        message='PE: botão de edição indisponível na tabela de ponto após aguardar carregamento e frame de resultados.')

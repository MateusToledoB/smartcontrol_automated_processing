import datetime as dt
from datetime import datetime, timedelta
import re
import time
import traceback

from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from utils.selenium_utils import SeleniumUtils
from utils.time_utils import TimeUtils
from utils.resultado_apontamento import (
    aguardar_notificacao, notificacoes_visiveis, conferir_batidas,
    recusa_apontamento, falha_apontamento,
)

class ApontamentoImparTemp:
    def __init__(self, driver, row_id, sheet_id, token, data_registro, hora_informada):
        self.driver = driver
        self.row_id = row_id
        self.sheet_id = sheet_id
        self.token = token
        self.data_registro = data_registro
        self.hora_informada = hora_informada

    def adjust(self, *, reavaliar=False):
        updates = []
        fase = "abertura do editor"
        salvamento_iniciado = False
        try:
            tratar = True
            SeleniumUtils.iframe_acess(self.driver, "/html/body/div[3]/div/div[1]/div/div/div[2]/div/iframe")

            WebDriverWait(self.driver, 10).until(
                EC.element_to_be_clickable((By.XPATH, "//a[@title='Editar']"))
            ).click()

            time.sleep(2)

            SeleniumUtils.iframe_acess(self.driver, "/html/body/div[2]/div/div[1]/div/div/div[2]/div/iframe")

            fase = "leitura do horário contratual"
            horario_contratual_colaborador = self.driver.find_element(By.XPATH, '//*[@selected="selected"]')
            horario_contratual_colaborador_str = horario_contratual_colaborador.get_attribute("innerText")
            # print(f"Horário contratual colaborador: {horario_contratual_colaborador_str}")

            if horario_contratual_colaborador_str == "FOLGA":
                pass
            else:
                horas = re.findall(r'(?<!CH\s)(\d{2}):(\d{2})', horario_contratual_colaborador_str)
                # print(horas)
                entrada_horario_contratual_time, saida_horario_contratual_time = TimeUtils.retorna_entrada_e_saida_HC(horas)
                # print(entrada_horario_contratual_time, saida_horario_contratual_time)
            fase = "contagem das batidas"
            element_xpath = '//*[@id="marcacoes_jornada_div"]/table/tbody'
            element = self.driver.find_element(By.XPATH, element_xpath)
            # Obtenha o número de linhas (elementos tr) dentro do corpo da tabela
            row_count = len(element.find_elements(By.TAG_NAME, "tr"))
            row_count = int(row_count)
            total_batidas = row_count - 5

            # print(total_batidas)

            if reavaliar and total_batidas in (2, 4, 6):
                fase = "conferência das batidas existentes"
                divergencia = conferir_batidas(
                    self.driver, total_batidas, self.data_registro, hora_informada=self.hora_informada)
                if divergencia:
                    return divergencia

            match total_batidas:
                case 1 | 3:

                    if horario_contratual_colaborador_str == 'FOLGA':
                        updates.append({"column": "Motivo Recusa", "value": "Marcação em dia de folga"})
                        updates.append({"column": "Status", "value": "Não Tratado"})
                    else:
                        fase = "leitura da batida existente"
                        data_marcacao = self.driver.find_element(
                            By.XPATH,
                            '//*[@id="marcacoes_jornada_div"]/table/tbody/tr[2]/td[2]'
                        ).get_attribute("innerText")

                        # converte para datetime.date
                        data_marcacao_dt = dt.datetime.strptime(data_marcacao, "%d/%m/%Y").date()

                        try:
                            hora_ajuste = self.driver.find_element(
                                By.XPATH,
                                '//*[@id="marcacoes_jornada_div"]/table/tbody/tr[2]/td[3]'
                            ).get_attribute("innerText")

                            # converte direto para datetime.time
                            hora_batidada_pelo_colaborador_time = dt.datetime.strptime(hora_ajuste, '%H:%M').time()

                        except Exception:
                            traceback.print_exc()
                            return recusa_apontamento("02.1 - Não foi possível ler o horário da batida existente. Nenhum salvamento de marcação iniciado.")

                        #print(f'hora batida pela pessoa: {hora_batidada_pelo_colaborador_time}')
                        turno = TimeUtils.define_turno_noturno_ou_diurno(entrada_horario_contratual_time, saida_horario_contratual_time)
                        #print(f'turno da pessoa: {turno}')

                        horario_pendente = TimeUtils.calcula_diferenca_entrada_saida(data_marcacao_dt, hora_batidada_pelo_colaborador_time, self.data_registro, entrada_horario_contratual_time, saida_horario_contratual_time, turno)
                        #print(f'o horario pendente é: {horario_pendente}')

                        fase = "validação do horário informado"
                        if self.hora_informada is None or self.hora_informada == "":
                            return recusa_apontamento("Marcação/Entrada não informada. Nenhum salvamento de marcação iniciado.")
                        if self.hora_informada == 'Preencher HC':
                            if horario_pendente == 'Saida':
                                horario_escrever = saida_horario_contratual_time.strftime("%H:%M:%S")  # "08:00:00"
                                if turno == 'Noturno':
                                    data_registro_date = dt.datetime.strptime(self.data_registro, "%d/%m/%Y").date()
                                    data_mais_um_dia = data_registro_date + dt.timedelta(days=1)
                                    data_mais_um_dia_str = data_mais_um_dia.strftime("%d/%m/%Y")
                                    data_escrever = data_mais_um_dia_str
                                else:
                                    data_escrever = self.data_registro
                                
                            else:
                                horario_escrever = entrada_horario_contratual_time.strftime("%H:%M:%S")  # "08:00:00"
                                data_escrever = self.data_registro
                                
                        else:
                            if horario_pendente == 'Saida':
                                pode_lancar_horario_informado = TimeUtils.verifica_proximidade(saida_horario_contratual_time, self.hora_informada)
                            elif horario_pendente == "Entrada":
                                #print('verificando a proximidade')
                                pode_lancar_horario_informado = TimeUtils.verifica_proximidade(entrada_horario_contratual_time, self.hora_informada)

                            if pode_lancar_horario_informado == True:
                                # print(f'Pode lançar o horário informado: {self.hora_informada}')
                                horario_escrever = self.hora_informada.strftime("%H:%M:%S")  # "08:00:00"
                                if turno == 'Noturno entrada 00' or turno == 'Diurno':
                                    data_escrever = self.data_registro
                                else:
                                    if horario_pendente == "Saida":
                                        data_registro_date = dt.datetime.strptime(self.data_registro, "%d/%m/%Y").date()
                                        data_mais_um_dia = data_registro_date + dt.timedelta(days=1)
                                        data_mais_um_dia_str = data_mais_um_dia.strftime("%d/%m/%Y")
                                        data_escrever = data_mais_um_dia_str
                                    else:
                                        data_escrever = self.data_registro
                            else:
                                updates.append({"column": "Motivo Recusa", "value": "Divergência no horário informado"})
                                updates.append({"column": "Status", "value": "Não Tratado"})
                                tratar = False
                                
                        if tratar == True:
                            # print(f'A data a ser lançada é: {data_escrever}')
                            fase = "preenchimento da marcação"
                            data_marcacao = self.driver.find_element(By.XPATH, '//*[@id="data_marcacao"]')
                            self.driver.execute_script("arguments[0].value = arguments[1];", data_marcacao, data_escrever)
                            time.sleep(1)
                            
                            # print(f'A hora a ser lançada é: {horario_escrever}')
                            campo_hora_marcacao = WebDriverWait(self.driver, 10).until(
                                EC.visibility_of_element_located((By.XPATH, "//*[@id='hora_marcacao']"))
                            )
                            campo_hora_marcacao.clear()
                            campo_hora_marcacao.send_keys(horario_escrever)
                            time.sleep(1)
                            WebDriverWait(self.driver, 200).until(
                                EC.invisibility_of_element_located((By.XPATH, "//*[@data-text='Aguarde...']"))
                            )
                            WebDriverWait(self.driver, 10).until(
                                EC.element_to_be_clickable((By.XPATH, "//*[@id='motivo_marcacao']"))
                            ).click()
                            time.sleep(1)
                            WebDriverWait(self.driver, 200).until(
                                EC.invisibility_of_element_located((By.XPATH, "//*[@data-text='Aguarde...']"))
                            )
                            WebDriverWait(self.driver, 10).until(
                                EC.element_to_be_clickable((By.XPATH, "//*[text()='Ajustes']"))
                            ).click()
                            time.sleep(1)
                            WebDriverWait(self.driver, 200).until(
                                EC.invisibility_of_element_located((By.XPATH, "//*[@data-text='Aguarde...']"))
                            )
                            fase = "localização do botão Salvar"
                            botao_salvar = WebDriverWait(self.driver, 10).until(
                                EC.element_to_be_clickable((By.XPATH, "(//*[@title='Salvar'])[3]"))
                            )
                            if reavaliar:
                                fase = "conferência da marcação antes de salvar"
                                divergencia = conferir_batidas(
                                    self.driver, total_batidas, self.data_registro,
                                    nova=(data_escrever, horario_escrever))
                                if divergencia:
                                    return divergencia
                            anteriores = notificacoes_visiveis(self.driver)
                            fase = "salvamento da marcação"
                            salvamento_iniciado = True
                            botao_salvar.click()  # Nunca repetir este clique automaticamente.
                            fase = "confirmação do salvamento"
                            notify = aguardar_notificacao(self.driver, anteriores, timeout=60)
                            print(f"[02.1] Linha {self.row_id} | Retorno do portal: {notify}", flush=True)

                            match notify:
                                case "Registro realizado com sucesso":
                                    updates.append({"column": "Status", "value": "Tratado"})
                                    
                                    
                                    self.driver.switch_to.default_content()
                                    elemento = WebDriverWait(self.driver, 10).until(
                                        EC.presence_of_element_located((By.XPATH, '//*[@title="Fechar"]'))
                                    )
                                    self.driver.execute_script("arguments[0].click();", elemento)

                                    try:
                                        elemento_hora_extra = WebDriverWait(self.driver, 10).until(
                                            EC.visibility_of_element_located((By.XPATH, f"//tr[.//*[normalize-space(text())='{self.data_registro}']]//*[contains(@style,'color: red')]"))
                                        )

                                        WebDriverWait(self.driver, 5).until(
                                            EC.element_to_be_clickable((By.XPATH, "//*[@id='hora_extra_button']"))
                                        ).click()

                                        SeleniumUtils.iframe_acess(self.driver, "/html/body/div[3]/div/div[1]/div/div/div[2]/div/iframe")
                                        
                                        xpath_select = f"(//div[@class='body'])[1]//table//tr[td[normalize-space()='{self.data_registro}']]//select"
                                        # print(xpath_select)

                                        select_hora_extra = WebDriverWait(self.driver, 10).until(
                                            EC.visibility_of_element_located((By.XPATH, xpath_select))
                                        )
                                        
                                        try:
                                            select_hora_extra.click()

                                        except Exception:
                                            select_hora_extra.click()
                                        
                                        elemento_ineficiencia = WebDriverWait(self.driver, 10).until(
                                            EC.element_to_be_clickable((
                                                By.XPATH, 
                                                f"""
                                                (//div[@class='body'])[1]
                                                //table
                                                //tr[td[normalize-space()='{self.data_registro}']]
                                                //select
                                                /option[normalize-space()='Ineficiência']
                                                """
                                                ))
                                            )
                                        elemento_ineficiencia.click()

                                        input_cr = WebDriverWait(self.driver, 10).until(
                                                EC.visibility_of_element_located((
                                                    By.XPATH,
                                                    f"""
                                                    //td[normalize-space()='{self.data_registro}']
                                                    /ancestor::tr
                                                    /following-sibling::tr
                                                    //td[contains(normalize-space(),'CR')]
                                                    /following-sibling::td//input[@type='text']
                                                    """
                                                ))
                                            )
                                        input_cr.send_keys("54648")
                                        elemento_ineficiencia.click()
                                        time.sleep(7)
                                        WebDriverWait(self.driver, 10).until(
                                            EC.visibility_of_element_located((By.XPATH, "//*[@value='Salvar']"))
                                        ).click()
                                        time.sleep(1)
                                        notify = WebDriverWait(self.driver, 50).until(EC.presence_of_element_located((By.XPATH,'//*[@id="top_pad_div"]/div/div/div[1]/span')))
                                        notify = notify.get_attribute("innerText")
                                        # print(f'Notificação hora extra: {notify}')
                                        if notify == "Registros salvos com sucesso":
                                            updates.append({"column": "Motivo Recusa", "value": f"{horario_escrever} - {data_escrever} - HE classificada"})

                                    except Exception as e:
                                        updates.append({"column": "Motivo Recusa", "value": f"{horario_escrever} - {data_escrever}"})

                                case "A diferença entre é menor do que duas horas.":        
                                    updates.append({"column": "Motivo Recusa", "value": "Horário muito próximo ao registro original."})
                                    updates.append({"column": "Status", "value": "Não Tratado"})
                                    
                                case "Registro não pode cruzar a jornada realizada seguinte":
                                    updates.append({"column": "Motivo Recusa", "value": "Possível erro na escala."})
                                    updates.append({"column": "Status", "value": "Não Tratado"})

                                case "Registro não pode cruzar a jornada realizada anterior":
                                    updates.append({"column": "Motivo Recusa", "value": "Divergencia SmartControl"})
                                    updates.append({"column": "Status", "value": "Não Tratado"})

                                case "Horário de registro já realizado":
                                    updates.append({"column": "Motivo Recusa", "value": "Horário de registro já realizado"})
                                    updates.append({"column": "Status", "value": "Não Tratado"})
                            
                                case _:
                                    return recusa_apontamento(f"02.1 - Retorno não reconhecido do portal: {notify}. Conferir o ponto antes de repetir.")

                case 0:
                    updates.append({"column": "Motivo Recusa", "value": "0 batidas encontradas"})
                    updates.append({"column": "Status", "value": "Não Tratado"})
                case 2:
                    updates.append({"column": "Motivo Recusa", "value": "2 batidas encontradas"})
                    updates.append({"column": "Status", "value": "Tratado"})
                case 4:
                    updates.append({"column": "Motivo Recusa", "value": "4 batidas encontradas"})
                    updates.append({"column": "Status", "value": "Tratado"})
                case 5:
                    updates.append({"column": "Motivo Recusa", "value": "5 batidas encontradas"})
                    updates.append({"column": "Status", "value": "Não Tratado"})
                case 6:
                    updates.append({"column": "Motivo Recusa", "value": "6 batidas encontradas"})
                    updates.append({"column": "Status", "value": "Tratado"})
                case _ if total_batidas >= 7:
                    updates.append({"column": "Motivo Recusa", "value": "Excesso batidas encontrado"})
                    updates.append({"column": "Status", "value": "Não Tratado"})
                case _:
                    return recusa_apontamento("02.1 - Contagem de batidas inválida. Nenhum salvamento de marcação iniciado.")

        except Exception as exc:
            traceback.print_exc()
            # A marcação já confirmada não deve ser reenviada se uma etapa posterior falhar.
            if any(u.get("column") == "Status" and u.get("value") == "Tratado" for u in updates):
                print(f"[02.1] Linha {self.row_id} | Marcação confirmada; falha posterior: {type(exc).__name__}", flush=True)
                return updates
            if not salvamento_iniciado:
                try:
                    if self.driver.find_elements(By.XPATH, "//span[@title='Fechado']//img[@src='/smartgps/images/bt_travar_d.png']"):
                        return recusa_apontamento("Ponto fechado.")
                    if self.driver.find_elements(By.XPATH, "//*[text()='Nenhum colaborador corresponde aos filtros de pesquisa selecionados']"):
                        return recusa_apontamento("CPF não encontrado")
                except Exception:
                    pass
            return falha_apontamento(fase, type(exc).__name__, salvamento_iniciado)

        if not updates:
            return falha_apontamento(fase, "resultado ausente", salvamento_iniciado)
        return updates

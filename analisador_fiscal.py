import PySimpleGUI as sg
import pandas as pd
import os
import xml.etree.ElementTree as ET
import numpy as np
import threading
import subprocess
import time
import logging
import sys
from queue import Queue, Empty

# --- 1. CONFIGURAÇÃO DE LOGS E REGRAS DE NEGÓCIO ---

CFOP_SEM_CREDITO_ICMS = [
    '1556', '2556', '1407', '2407', '1551', '2551', '1406', '2406',
    '1403', '2403', '1653', '2653'
]
CFOP_SEM_CREDITO_IPI = [
    '1102', '2102', '1403', '2403', '1556', '2556', '1407', '2407',
    '1551', '2551', '1406', '2406', '1653', '2653'
]

# Handler customizado para redirecionar logs para o elemento Multiline via Queue
class QueueHandler(logging.Handler):
    def __init__(self, queue):
        super().__init__()
        self.queue = queue

    def emit(self, record):
        self.queue.put(self.format(record))

def setup_logging(log_queue=None):
    LOGS_DIR = os.path.join(os.path.expanduser("~"), "Documents", "Logs_Analisador_Fiscal")
    log_filename = None
    try:
        os.makedirs(LOGS_DIR, exist_ok=True)
        timestamp = time.strftime("%Y-%m-%d_%H-%M-%S")
        log_filename = os.path.join(LOGS_DIR, f'analise_{timestamp}.log')
    except OSError as e:
        sg.popup_error(f"Não foi possível criar a pasta de logs.\nVerifique permissões.\nCaminho: {LOGS_DIR}\nErro: {e}", title="Erro de Log")

    logger = logging.getLogger()
    logger.setLevel(logging.INFO)
    if logger.hasHandlers():
        logger.handlers.clear()

    if log_filename:
        file_handler = logging.FileHandler(log_filename, encoding='utf-8')
        file_formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
        file_handler.setFormatter(file_formatter)
        logger.addHandler(file_handler)

    if log_queue:
        queue_handler = QueueHandler(log_queue)
        queue_formatter = logging.Formatter('[%(asctime)s] %(message)s', '%H:%M:%S')
        queue_handler.setFormatter(queue_formatter)
        logger.addHandler(queue_handler)

    return log_filename

# --- 2. LÓGICA DE ANÁLISE (BACKEND) ---

def extrair_dados_sped(caminho_arquivo_sped: str) -> pd.DataFrame:
    logging.info('Lendo e processando arquivo SPED...')
    dados_completos = []
    current_invoice_data = {}
    current_cfops = set()

    try:
        with open(caminho_arquivo_sped, 'r', encoding='latin-1') as f:
            for linha in f:
                campos = linha.strip().split('|')
                reg_type = campos[1] if len(campos) > 1 else None

                if reg_type == 'C100':
                    if current_invoice_data:
                        current_invoice_data['CFOP_SPED'] = '/'.join(sorted(list(current_cfops)))
                        dados_completos.append(current_invoice_data)

                    current_cfops = set()
                    if len(campos) > 27:
                        current_invoice_data = {
                            'CHV_NFE': campos[9],
                            'VL_DOC_SPED': campos[12],
                            'ICMS_SPED': campos[19],
                            'ICMS_ST_SPED': campos[21],
                            'IPI_SPED': campos[22],
                            'PIS_SPED': campos[26],
                            'COFINS_SPED': campos[27],
                            'FCP_ST_SPED': '0,00',
                            'IPI_DEVOL_SPED': '0,00',
                            'ICMS_SN_SPED': '0,00',
                            'ICMS_MONO_SPED': '0,00',
                        }
                    else:
                        current_invoice_data = {}

                elif reg_type == 'C170' and current_invoice_data:
                    if len(campos) > 11 and campos[11]: current_cfops.add(campos[11])

            if current_invoice_data:
                current_invoice_data['CFOP_SPED'] = '/'.join(sorted(list(current_cfops)))
                dados_completos.append(current_invoice_data)
    except Exception as e:
        raise Exception(f"Erro inesperado ao ler o arquivo SPED: {e}")

    if not dados_completos:
        raise Exception("Nenhum registro C100 válido foi encontrado no SPED.")

    df_sped = pd.DataFrame(dados_completos)
    for col in ['VL_DOC_SPED', 'ICMS_SPED', 'ICMS_ST_SPED', 'IPI_SPED', 'PIS_SPED', 'COFINS_SPED', 'IPI_DEVOL_SPED', 'FCP_ST_SPED', 'ICMS_SN_SPED', 'ICMS_MONO_SPED']:
        df_sped[col] = pd.to_numeric(df_sped[col].str.replace(',', '.'), errors='coerce').fillna(0)

    df_sped = df_sped.fillna('')
    df_sped.drop_duplicates(subset=['CHV_NFE'], keep='first', inplace=True)
    return df_sped

def processar_pasta_xml(pasta_xmls: str, event_queue: Queue) -> pd.DataFrame:
    logging.info('Lendo arquivos XML...')
    dados_totais = []
    ns = {'nfe': 'http://www.portalfiscal.inf.br/nfe'}

    try:
        lista_arquivos_xml = [os.path.join(pasta_xmls, f) for f in os.listdir(pasta_xmls) if f.lower().endswith('.xml')]
    except FileNotFoundError:
        raise Exception(f"A pasta de XMLs não foi encontrada: {pasta_xmls}")
    if not lista_arquivos_xml:
        raise Exception(f"Nenhum arquivo .xml encontrado na pasta '{pasta_xmls}'.")

    for arquivo in lista_arquivos_xml:
        try:
            tree = ET.parse(arquivo)
            root = tree.getroot()
            chave_element = root.find('.//nfe:infProt/nfe:chNFe', ns)
            chave_nfe = chave_element.text if chave_element is not None else root.find('.//nfe:infNFe', ns).attrib.get('Id', '').replace('NFe', '')
            if not chave_nfe: continue

            icms_tot_element = root.find('.//nfe:ICMSTot', ns)
            dados_impostos = {'VL_DOC_XML': 0.0, 'ICMS_XML': 0.0, 'ICMS_ST_XML': 0.0, 'IPI_XML': 0.0, 'IPI_DEVOL_XML': 0.0, 'FCP_ST_XML': 0.0}
            if icms_tot_element is not None:
                dados_impostos['VL_DOC_XML'] = float(icms_tot_element.find('nfe:vNF', ns).text or 0)
                dados_impostos['ICMS_XML'] = float(icms_tot_element.find('nfe:vICMS', ns).text or 0)
                dados_impostos['ICMS_ST_XML'] = float(icms_tot_element.find('nfe:vST', ns).text or 0)
                dados_impostos['IPI_XML'] = float(icms_tot_element.find('nfe:vIPI', ns).text or 0)
                dados_impostos['IPI_DEVOL_XML'] = float(icms_tot_element.find('nfe:vIPIDevol', ns).text or 0)
                dados_impostos['FCP_ST_XML'] = float(icms_tot_element.find('nfe:vFCPST', ns).text or 0)

            cfops_set, icms_sn_total, icms_mono_total = set(), 0.0, 0.0

            for item in root.findall('.//nfe:det', ns):
                cfop_element = item.find('.//nfe:CFOP', ns)
                if cfop_element is not None and cfop_element.text:
                    cfops_set.add(cfop_element.text)

                imposto_element = item.find('.//nfe:imposto', ns)
                if imposto_element is not None:
                    icms_sn_element = imposto_element.find('.//nfe:vCredICMSSN', ns)
                    if icms_sn_element is not None and icms_sn_element.text:
                        icms_sn_total += float(icms_sn_element.text)

                    icms_mono_element = imposto_element.find('.//nfe:vICMSMono', ns)
                    if icms_mono_element is not None and icms_mono_element.text:
                        icms_mono_total += float(icms_mono_element.text)

            dados_totais.append({
                'CHV_NFE': chave_nfe, 'CFOP_XML': '/'.join(sorted(list(cfops_set))),
                'ICMS_SN_XML': icms_sn_total, 'ICMS_MONO_XML': icms_mono_total,
                **dados_impostos
            })
        except ET.ParseError:
            logging.warning(f"Ignorando XML mal formatado: {os.path.basename(arquivo)}")
            event_queue.put(('-XML_PARSE_ERROR-', os.path.basename(arquivo)))
            continue

    if not dados_totais: raise Exception("Nenhum XML válido foi processado.")
    return pd.DataFrame(dados_totais)

def check_cfop_status(row):
    xml_cfops_str = str(row.get('CFOP_XML', ''))
    sped_cfops_str = str(row.get('CFOP_SPED', ''))

    xml_cfops = xml_cfops_str.split('/') if xml_cfops_str else []
    sped_cfops = sped_cfops_str.split('/') if sped_cfops_str else []

    if len(xml_cfops) > 1 or len(sped_cfops) > 1: return 'REVISAR'

    xml_cfop = xml_cfops[0] if xml_cfops else ''
    sped_cfop = sped_cfops[0] if sped_cfops else ''

    if not xml_cfop or not sped_cfop: return 'N/A'

    expected_sped_cfop = xml_cfop
    if xml_cfop.startswith('5'): expected_sped_cfop = '1' + xml_cfop[1:]
    elif xml_cfop.startswith('6'): expected_sped_cfop = '2' + xml_cfop[1:]

    return 'OK' if sped_cfop == expected_sped_cfop else 'DIVERGENTE'

def executar_analise_completa(caminho_sped: str, pasta_xmls: str, event_queue: Queue):
    try:
        logging.info("Análise iniciada.")

        df_sped = extrair_dados_sped(caminho_sped)
        logging.info(f"SPED: {len(df_sped)} notas únicas lidas.")

        df_xml = processar_pasta_xml(pasta_xmls, event_queue) # Passa a event_queue aqui
        logging.info(f"XMLs: {len(df_xml)} notas lidas.")

        logging.info('Cruzando e analisando dados...')

        df_recon = pd.merge(df_xml, df_sped, on='CHV_NFE', how='outer')

        numeric_cols = [
            'VL_DOC_XML', 'VL_DOC_SPED', 'ICMS_XML', 'ICMS_SPED',
            'ICMS_ST_XML', 'ICMS_ST_SPED', 'FCP_ST_XML', 'FCP_ST_SPED',
            'ICMS_SN_XML', 'ICMS_SN_SPED', 'ICMS_MONO_XML', 'ICMS_MONO_SPED',
            'IPI_XML', 'IPI_SPED', 'IPI_DEVOL_XML', 'IPI_DEVOL_SPED',
            'PIS_SPED', 'COFINS_SPED'
        ]
        string_cols = [ 'CHV_NFE', 'CFOP_XML', 'CFOP_SPED' ]

        for col in numeric_cols:
            if col not in df_recon.columns: df_recon[col] = 0
        for col in string_cols:
            if col not in df_recon.columns: df_recon[col] = ''

        df_recon[numeric_cols] = df_recon[numeric_cols].fillna(0)
        df_recon[string_cols] = df_recon[string_cols].fillna('')

        df_recon['STATUS_CFOP'] = df_recon.apply(check_cfop_status, axis=1)

        impostos_a_verificar = ['ICMS', 'ICMS_ST', 'IPI', 'IPI_DEVOL', 'FCP_ST', 'ICMS_SN', 'ICMS_MONO']
        for imposto in impostos_a_verificar:
            xml_col, sped_col = f'{imposto}_XML', f'{imposto}_SPED'
            status_col = f'STATUS_{imposto}'

            cond_valores_iguais = np.isclose(df_recon[xml_col], df_recon[sped_col])

            if imposto == 'ICMS':
                cond_cfop_sem_credito = df_recon['CFOP_SPED'].isin(CFOP_SEM_CREDITO_ICMS)
                df_recon[status_col] = np.where(cond_valores_iguais | cond_cfop_sem_credito, 'OK', 'DIVERGENTE')
            elif imposto == 'IPI':
                cond_cfop_sem_credito = df_recon['CFOP_SPED'].isin(CFOP_SEM_CREDITO_IPI)
                df_recon[status_col] = np.where(cond_valores_iguais | cond_cfop_sem_credito, 'OK', 'DIVERGENTE')
            else:
                df_recon[status_col] = np.where(cond_valores_iguais, 'OK', 'DIVERGENTE')

        conditions_valor = [
            (df_recon['VL_DOC_XML'] > 0) & np.isclose(df_recon['VL_DOC_XML'], df_recon['VL_DOC_SPED']),
            (~np.isclose(df_recon['VL_DOC_XML'], df_recon['VL_DOC_SPED'])) & (df_recon['VL_DOC_XML'] > 0) & (df_recon['VL_DOC_SPED'] > 0),
            (df_recon['VL_DOC_SPED'] > 0) & (df_recon['VL_DOC_XML'] == 0),
            (df_recon['VL_DOC_XML'] > 0) & (df_recon['VL_DOC_SPED'] == 0)
        ]
        choices_valor = ["OK", "DIVERGENTE", "FALTA XML", "FALTA NO SPED"]
        df_recon['STATUS_VALOR'] = np.select(conditions_valor, choices_valor, default="REVISAR")

        status_cols = [col for col in df_recon.columns if 'STATUS_' in col and col != 'STATUS_VALOR']
        df_recon.loc[df_recon['STATUS_VALOR'].isin(['FALTA XML', 'FALTA NO SPED']), status_cols] = 'N/A'

        logging.info("Calculando e analisando PIS/COFINS...")
        df_recon['BC_PIS_COFINS_CALC'] = (df_recon['VL_DOC_XML'] -
                                          df_recon['ICMS_XML'] -
                                          df_recon['ICMS_SN_XML'] -
                                          df_recon['ICMS_ST_XML'] -
                                          df_recon['FCP_ST_XML'] -
                                          df_recon['IPI_XML'] -
                                          df_recon['IPI_DEVOL_XML'])

        df_recon['PIS_CALC'] = df_recon['BC_PIS_COFINS_CALC'] * 0.0165
        df_recon['COFINS_CALC'] = df_recon['BC_PIS_COFINS_CALC'] * 0.0760

        df_recon['STATUS_PIS'] = np.where(np.isclose(df_recon['PIS_CALC'], df_recon['PIS_SPED']), 'OK', 'DIVERGENTE')
        df_recon['STATUS_COFINS'] = np.where(np.isclose(df_recon['COFINS_CALC'], df_recon['COFINS_SPED']), 'OK', 'DIVERGENTE')

        for imposto in ['ICMS', 'ICMS_ST', 'IPI', 'IPI_DEVOL', 'FCP_ST', 'ICMS_SN', 'ICMS_MONO']:
            df_recon[f'DIFERENCA_{imposto}'] = df_recon[f'{imposto}_XML'] - df_recon[f'{imposto}_SPED']

        df_recon['DIFERENCA_PIS'] = df_recon['PIS_CALC'] - df_recon['PIS_SPED']
        df_recon['DIFERENCA_COFINS'] = df_recon['COFINS_CALC'] - df_recon['COFINS_SPED']

        cols_dif_total = [f'DIFERENCA_{c}' for c in ['ICMS', 'ICMS_ST', 'IPI', 'IPI_DEVOL', 'FCP_ST', 'ICMS_SN', 'ICMS_MONO', 'PIS', 'COFINS']]
        df_recon['DIFERENCA_TOTAL_IMPOSTOS'] = df_recon[cols_dif_total].sum(axis=1)

        logging.info('Gerando relatório em Excel com formatação...')
        caminho_saida = os.path.join(os.path.dirname(caminho_sped), 'Relatorio_Conciliacao_Completa.xlsx')

        colunas_relatorio = [
            'CHV_NFE', 'STATUS_VALOR', 'VL_DOC_XML', 'VL_DOC_SPED',
            'BC_PIS_COFINS_CALC',
            'STATUS_CFOP', 'CFOP_XML', 'CFOP_SPED',
            'STATUS_ICMS', 'ICMS_XML', 'ICMS_SPED', 'DIFERENCA_ICMS',
            'STATUS_ICMS_ST', 'ICMS_ST_XML', 'ICMS_ST_SPED', 'DIFERENCA_ICMS_ST',
            'STATUS_FCP_ST', 'FCP_ST_XML', 'FCP_ST_SPED', 'DIFERENCA_FCP_ST',
            'STATUS_ICMS_SN', 'ICMS_SN_XML', 'ICMS_SN_SPED', 'DIFERENCA_ICMS_SN',
            'STATUS_ICMS_MONO', 'ICMS_MONO_XML', 'ICMS_MONO_SPED', 'DIFERENCA_ICMS_MONO',
            'STATUS_IPI', 'IPI_XML', 'IPI_SPED', 'DIFERENCA_IPI',
            'STATUS_IPI_DEVOL', 'IPI_DEVOL_XML', 'IPI_DEVOL_SPED', 'DIFERENCA_IPI_DEVOL',
            'STATUS_PIS', 'PIS_CALC', 'PIS_SPED', 'DIFERENCA_PIS',
            'STATUS_COFINS', 'COFINS_CALC', 'COFINS_SPED', 'DIFERENCA_COFINS',
            'DIFERENCA_TOTAL_IMPOSTOS'
        ]

        for col in colunas_relatorio:
            if col not in df_recon.columns:
                df_recon[col] = 0.0 if 'DIFERENCA' in col or 'VL_' in col or 'PIS' in col or 'COFINS' in col or 'ICMS' in col else 'N/A'

        writer = pd.ExcelWriter(caminho_saida, engine='xlsxwriter')
        df_recon[colunas_relatorio].to_excel(writer, sheet_name='Conciliacao', index=False, freeze_panes=(1, 1))

        workbook = writer.book
        worksheet = writer.sheets['Conciliacao']

        # --- Formatos ---
        header_format = workbook.add_format({'bold': True, 'text_wrap': True, 'valign': 'top', 'fg_color': '#1F4E78', 'font_color': 'white', 'border': 1})
        money_format = workbook.add_format({'num_format': 'R$ #,##0.00', 'border': 1})
        text_format = workbook.add_format({'border': 1})

        status_ok_format = workbook.add_format({'bg_color': '#C6EFCE', 'font_color': '#006100', 'border': 1})
        status_divergente_format = workbook.add_format({'bg_color': '#FFC7CE', 'font_color': '#9C0006', 'border': 1})
        status_revisar_format = workbook.add_format({'bg_color': '#FFEB9C', 'font_color': '#9C6500', 'border': 1})
        status_falta_format = workbook.add_format({'bg_color': '#D9E1F2', 'font_color': '#2F5496', 'border': 1})
        status_na_format = workbook.add_format({'bg_color': '#F2F2F2', 'font_color': '#808080', 'border': 1})

        # --- Aplicando Formatação ---
        for col_num, value in enumerate(df_recon[colunas_relatorio].columns.values):
            worksheet.write(0, col_num, value, header_format)

        # Formatação Condicional para Status
        status_cols_indices = {col: i for i, col in enumerate(colunas_relatorio) if 'STATUS' in col}
        for col, i in status_cols_indices.items():
            worksheet.conditional_format(1, i, len(df_recon), i, {'type': 'cell', 'criteria': '==', 'value': '"OK"', 'format': status_ok_format})
            worksheet.conditional_format(1, i, len(df_recon), i, {'type': 'cell', 'criteria': '==', 'value': '"DIVERGENTE"', 'format': status_divergente_format})
            worksheet.conditional_format(1, i, len(df_recon), i, {'type': 'cell', 'criteria': '==', 'value': '"REVISAR"', 'format': status_revisar_format})
            worksheet.conditional_format(1, i, len(df_recon), i, {'type': 'cell', 'criteria': '==', 'value': '"FALTA XML"', 'format': status_falta_format})
            worksheet.conditional_format(1, i, len(df_recon), i, {'type': 'cell', 'criteria': '==', 'value': '"FALTA NO SPED"', 'format': status_falta_format})
            worksheet.conditional_format(1, i, len(df_recon), i, {'type': 'cell', 'criteria': '==', 'value': '"N/A"', 'format': status_na_format})

        # Formatação de colunas e largura
        for i, col_name in enumerate(colunas_relatorio):
            is_money = any(s in col_name for s in ['VL_', 'ICMS', 'IPI', 'FCP', 'DIFERENCA', 'PIS', 'COFINS', 'CALC'])
            column_len = max(df_recon[col_name].astype(str).map(len).max(), len(col_name))
            worksheet.set_column(i, i, column_len + 2, money_format if is_money else text_format)

        writer.close()
        event_queue.put(('-THREAD_DONE-', caminho_saida))

    except Exception as e:
        logging.exception("Ocorreu uma falha crítica na análise.")
        event_queue.put(('-THREAD_ERROR-', str(e)))

# --- 3. INTERFACE GRÁFICA (FRONTEND) ---
def open_file(filepath):
    """Abre um arquivo com o programa padrão do sistema (cross-platform)."""
    try:
        if sys.platform == "win32":
            os.startfile(os.path.abspath(filepath))
        elif sys.platform == "darwin": # macOS
            subprocess.run(["open", os.path.abspath(filepath)], check=True)
        else: # linux
            subprocess.run(["xdg-open", os.path.abspath(filepath)], check=True)
    except (OSError, subprocess.CalledProcessError) as e:
        sg.popup_error(f"Não foi possível abrir o arquivo '{os.path.basename(filepath)}'.\n\nErro: {e}", title="Erro ao Abrir")

def criar_e_rodar_interface():
    sg.theme('SystemDefaultForReal')

    frame_inputs = [
        [sg.Text('Arquivo SPED Fiscal:', size=(20, 1)), sg.Input(key='-SPED_FILE-', readonly=True, expand_x=True), sg.FileBrowse('Procurar', file_types=(("Arquivos de Texto", "*.txt"),))],
        [sg.Text('Pasta com XMLs:', size=(20, 1)), sg.Input(key='-XML_FOLDER-', readonly=True, expand_x=True), sg.FolderBrowse('Procurar')],
    ]

    frame_output = [
         [sg.Multiline(size=(80, 15), key='-OUTPUT-', disabled=True, autoscroll=True, expand_x=True, expand_y=True)]
    ]

    layout = [
        [sg.Titlebar('Analisador Fiscal Massucatti', background_color='#1F4E78')],
        [sg.Text('Analisador Fiscal SPED vs XMLs', font=('Helvetica', 18, 'bold'), justification='center', expand_x=True, pad=(0, 10))],
        [sg.Frame('Arquivos de Entrada', frame_inputs, font=('Helvetica', 12, 'bold'), expand_x=True)],
        [sg.Frame('Progresso da Análise', frame_output, font=('Helvetica', 12, 'bold'), expand_x=True, expand_y=True)],
        [sg.Push(), sg.Button('Iniciar Análise', key='-START-', disabled=True, size=(20, 2), font=('Helvetica', 12)), sg.Push()],
        [sg.StatusBar('Aguardando seleção dos arquivos...', key='-STATUS_TEXT-', justification='left')]
    ]

    window = sg.Window('Analisador Fiscal Massucatti', layout, size=(800, 600), finalize=True, resizable=True)
    window.set_min_size((700, 500))

    log_queue = Queue()
    event_queue = Queue() # Fila separada para eventos
    log_filename = setup_logging(log_queue)
    analysis_thread = None
    report_path = None

    while True:
        event, values = window.read(timeout=100)

        # --- Processamento da Fila de Logs ---
        try:
            while True:
                record = log_queue.get_nowait()
                window['-OUTPUT-'].print(record)
        except Empty:
            pass

        if event == sg.WIN_CLOSED:
            break

        if event in ('-SPED_FILE-', '-XML_FOLDER-'):
            if all([values['-SPED_FILE-'], values['-XML_FOLDER-']]):
                window['-START-'].update(disabled=False)
                window['-STATUS_TEXT-'].update('Pronto para iniciar a análise.')
            else:
                window['-START-'].update(disabled=True)

        if event == '-START-':
            window['-OUTPUT-'].update('')
            log_filename = setup_logging(log_queue) # Reconfigura o logger para a nova execução

            window['-START-'].update(disabled=True, text='Analisando...')
            window['-STATUS_TEXT-'].update('Análise em andamento... Por favor, aguarde.')

            analysis_thread = threading.Thread(target=executar_analise_completa, args=(
                values['-SPED_FILE-'], values['-XML_FOLDER-'], event_queue # Passa a event_queue
            ), daemon=True)
            analysis_thread.start()

        # --- Processamento de Eventos da Thread ---
        try:
            thread_event, thread_values = event_queue.get_nowait()

            if thread_event == '-XML_PARSE_ERROR-':
                sg.popup_warning(
                    f"O seguinte arquivo XML está mal formatado ou corrompido e será ignorado:\n\n{thread_values}\n\nPor favor, verifique o arquivo manualmente.",
                    title="Aviso de XML Inválido"
                )

            elif thread_event == '-THREAD_DONE-':
                report_path = thread_values
                window['-STATUS_TEXT-'].update('Análise concluída com sucesso!')
                logging.info(f"Relatório salvo em: {report_path}")
                window['-START-'].update(disabled=False, text='Iniciar Análise')

                if sg.popup_yes_no('Análise concluída com sucesso!\nDeseja abrir o relatório agora?', title="Sucesso") == 'Yes':
                    open_file(report_path)

            elif thread_event == '-THREAD_ERROR-':
                error_message = thread_values
                window['-STATUS_TEXT-'].update('ERRO: A análise falhou.')
                log_msg_display = f"Consulte o arquivo de log para mais detalhes técnicos:\n{log_filename}" if log_filename else "Não foi possível criar o arquivo de log."
                sg.popup_error(
                    f"A análise encontrou um erro crítico.\n\nDetalhe: {error_message}\n\n{log_msg_display}",
                    title="Erro na Análise"
                )
                window['-START-'].update(disabled=False, text='Iniciar Análise')

        except Empty:
            pass

    window.close()

if __name__ == "__main__":
    criar_e_rodar_interface()
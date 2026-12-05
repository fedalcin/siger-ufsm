import streamlit as st
from supabase import create_client, Client
import pandas as pd
from datetime import datetime, date
import os
import io
import bcrypt
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from cryptography.fernet import Fernet
import base64
from fpdf import FPDF
from datetime import datetime, date, timezone, timedelta
import requests
import sqlite3

# ---------------------------------------------------------
# MÓDULO DE CRIPTOGRAFIA E NOTIFICAÇÕES POR E-MAIL (SMTP)
# ---------------------------------------------------------
def _obter_chave_fernet():
    key_base = st.secrets["SUPABASE_KEY"][:32].zfill(32)
    return base64.urlsafe_b64encode(key_base.encode())

def criptografar_texto(texto):
    if not texto: return ""
    f = Fernet(_obter_chave_fernet())
    return f.encrypt(texto.encode()).decode()

def descriptografar_texto(texto_cripto):
    if not texto_cripto: return ""
    try:
        f = Fernet(_obter_chave_fernet())
        return f.decrypt(texto_cripto.encode()).decode()
    except Exception:
        return texto_cripto

def obter_configuracoes_smtp():
    smtp_conf = {}
    try:
        res = supabase.table("configuracoes").select("chave, valor").like("chave", "smtp_%").execute()
        if res.data:
            mapa = {i["chave"]: i["valor"] for i in res.data}
            smtp_conf["server"] = mapa.get("smtp_server")
            smtp_conf["port"] = mapa.get("smtp_port", 587)
            smtp_conf["email"] = mapa.get("smtp_email")
            
            senha_cripto = mapa.get("smtp_password", "")
            smtp_conf["password"] = descriptografar_texto(senha_cripto)
    except Exception as e:
        print(f"Erro ao buscar SMTP do banco: {e}")

    if not smtp_conf.get("server") or not smtp_conf.get("email"):
        secrets_smtp = st.secrets.get("smtp", {})
        smtp_conf["server"] = secrets_smtp.get("server")
        smtp_conf["port"] = secrets_smtp.get("port", 587)
        smtp_conf["email"] = secrets_smtp.get("email")
        smtp_conf["password"] = secrets_smtp.get("password")

    server = smtp_conf.get("server")
    port = smtp_conf.get("port", 587)
    email = smtp_conf.get("email")
    password = smtp_conf.get("password")

    return server, port, email, password

def obter_emails_unidade_ou_usuario(unidade_sigla=None, nome_usuario=None):
    emails = []
    try:
        if nome_usuario and nome_usuario not in ["Toda a Unidade", "Todos os Servidores / Gestores"]:
            res_usr = supabase.table("usuarios").select("email").ilike("nome", f"%{nome_usuario.strip()}%").eq("ativo", True).execute()
            if res_usr.data:
                emails.extend([u["email"] for u in res_usr.data if u.get("email")])

        if unidade_sigla and unidade_sigla != "S/U":
            res_u_email = supabase.table("unidades").select("email_unidade").eq("sigla", unidade_sigla).execute()
            if res_u_email.data:
                em_sec = res_u_email.data[0].get("email_unidade")
                if em_sec:
                    emails.append(em_sec.strip())

            res_unid_usrs = supabase.table("usuarios").select("email").eq("unidade_sigla", unidade_sigla).eq("ativo", True).execute()
            if res_unid_usrs.data:
                emails.extend([u["email"] for u in res_unid_usrs.data if u.get("email")])

    except Exception as e:
        print(f"Erro ao buscar e-mails para notificação: {e}")
        
    return list(set(emails))

def enviar_email_notificacao_siger(destinatarios_list, assunto, corpo_html):
    """
    Envia e-mail de notificação e retorna (sucesso, mensagem_detalhada).
    Suporta automaticamente conexões TLS (587) e SSL (465).
    """
    try:
        smtp_server, smtp_port, smtp_user, smtp_password = obter_configuracoes_smtp()
        
        if not smtp_server or not smtp_user or not smtp_password:
            return False, "Configurações de SMTP incompletas ou não cadastradas no sistema."

        emails_validos = list(set([e.strip().lower() for e in destinatarios_list if e and "@" in e]))
        if not emails_validos:
            return False, f"Nenhum e-mail válido encontrado na lista de destinatários: {destinatarios_list}"

        porta = int(smtp_port)

        msg = MIMEMultipart("alternative")
        msg["Subject"] = assunto
        msg["From"] = f"SIGER - Sistema de Gestão de Riscos <{smtp_user}>"
        msg["To"] = ", ".join(emails_validos)

        parte_html = MIMEText(corpo_html, "html", "utf-8")
        msg.attach(parte_html)

        # Trata conexões SSL puras (normalmente porta 465)
        if porta == 465:
            with smtplib.SMTP_SSL(smtp_server, porta, timeout=15) as server:
                server.login(smtp_user, smtp_password)
                server.sendmail(smtp_user, emails_validos, msg.as_string())
        # Trata conexões com upgrade TLS (portas 587, 25, etc.)
        else:
            with smtplib.SMTP(smtp_server, porta, timeout=15) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                server.login(smtp_user, smtp_password)
                server.sendmail(smtp_user, emails_validos, msg.as_string())

        return True, f"E-mail enviado com sucesso para: {', '.join(emails_validos)}"

    except smtplib.SMTPServerDisconnected:
        return False, f"O servidor SMTP ({smtp_server}:{smtp_port}) encerrou a conexão inesperadamente. Verifique a porta (465 para SSL / 587 para TLS) ou bloqueios de firewall."
    except smtplib.SMTPAuthenticationError:
        return False, "Falha de autenticação SMTP: Usuário ou Senha de Aplicativo incorretos."
    except smtplib.SMTPConnectError:
        return False, f"Não foi possível conectar ao servidor SMTP ({smtp_server}:{smtp_port})."
    except Exception as e:
        return False, f"Erro ao enviar e-mail: {str(e)}"

def verificar_prazo_curto_ao_salvar(tipo_entidade, identificador_chave, data_alvo_str, descricao_item):
    """
    Verifica no momento do cadastro/edição/reativação se o vencimento ocorre
    antes do fim da janela das duas próximas semanas (ou já está vencido).
    Se sim: exibe alerta imediato na tela e grava na tabela 'configuracoes'
    que este ciclo já foi notificado (evitando envio de e-mail redundante).
    """
    if not data_alvo_str:
        return None

    try:
        dt_alvo = datetime.strptime(str(data_alvo_str)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None

    hoje = date.today()
    # Fim da janela das duas próximas semanas (Domingo da 2ª semana seguinte)
    data_inicio_janela = hoje + timedelta(days=(7 - hoje.weekday()))
    data_fim_janela = data_inicio_janela + timedelta(days=13)

    if dt_alvo <= data_fim_janela:
        # Grava na tabela configuracoes que este ciclo já foi alertado no cadastro/edição
        supabase.table("configuracoes").upsert({
            "chave": identificador_chave,
            "valor": str(data_alvo_str)[:10]
        }, on_conflict="chave").execute()

        dt_fmt = formatar_data_br(str(data_alvo_str)[:10])
        if dt_alvo < hoje:
            return f"⚠️ **Atenção:** {tipo_entidade} ({descricao_item}) foi salvo(a) com data já vencida (**{dt_fmt}**). Como o prazo é imediato, nenhum e-mail automático de lembrete será disparado."
        else:
            return f"⏰ **Aviso de Prazo Curto:** {tipo_entidade} ({descricao_item}) vence em **{dt_fmt}** (dentro das próximas duas semanas). Considere este aviso como notificação inicial — nenhum e-mail redundante será enviado."

    return None

def verificar_e_enviar_alertas_semanais(forcar_envio=False):
    """
    Executa 1x por semana (no primeiro login da semana).
    Varre Riscos ('Monitorado') e Ações de Tratamento (ativas) cujos prazos
    caem estritamente nas duas próximas semanas (próxima segunda até domingo da 2ª semana).
    Ignora itens já alertados no cadastro ou em semanas anteriores.
    """
    hoje = date.today()
    ano_iso, semana_iso, _ = hoje.isocalendar()
    semana_atual_chave = f"{ano_iso}-W{semana_iso:02d}"

    # Janela estrita: próxima segunda-feira até o domingo da 2ª semana seguinte (14 dias exatos)
    data_inicio_janela = hoje + timedelta(days=(7 - hoje.weekday()))
    data_fim_janela = data_inicio_janela + timedelta(days=13)

    enviados = 0
    erros = []

    try:
        # 1. Trava semanal
        if not forcar_envio:
            res_sem = supabase.table("configuracoes")\
                .select("valor")\
                .eq("chave", "ultima_semana_varredura_alertas")\
                .execute()
            if res_sem.data and res_sem.data[0].get("valor") == semana_atual_chave:
                return 0, []

        # 2. Carrega histórico de alertas já registrados
        res_cfg = supabase.table("configuracoes")\
            .select("chave, valor")\
            .like("chave", "alerta_%")\
            .execute()
        alertas_registrados = {item["chave"]: item["valor"] for item in (res_cfg.data or [])}

        # PARTE A: REVISÃO PERIÓDICA DE RISCOS
        res_riscos = supabase.table("riscos")\
            .select("id, evento, unidade, gestor_risco, periodicidade_revisao, proxima_revisao")\
            .eq("situacao_status", "Monitorado")\
            .not_.is_("proxima_revisao", "null")\
            .execute()

        for r in (res_riscos.data or []):
            r_id = r["id"]
            prox_rev_str = str(r.get("proxima_revisao"))[:10]
            try:
                dt_rev = datetime.strptime(prox_rev_str, "%Y-%m-%d").date()
            except ValueError:
                continue

            if not (data_inicio_janela <= dt_rev <= data_fim_janela):
                continue

            chave_ctrl = f"alerta_revisao_risco_{r_id}"
            if not forcar_envio and alertas_registrados.get(chave_ctrl) == prox_rev_str:
                continue

            destinatarios = obter_emails_unidade_ou_usuario(
                unidade_sigla=r.get("unidade"),
                nome_usuario=r.get("gestor_risco")
            )
            if not destinatarios:
                erros.append(f"Risco #{r_id}: nenhum e-mail encontrado.")
                continue

            dt_fmt = formatar_data_br(prox_rev_str)
            assunto = f"⏰ [SIGER] Alerta de Revisão Periódica - Risco #{r_id} (Venc. {dt_fmt})"
            corpo_html = f"""
            <div style="font-family: Arial, sans-serif; color: #333;">
                <h3 style="color: #002147;">⏰ Lembrete de Revisão Periódica de Risco</h3>
                <p>Olá,</p>
                <p>O risco abaixo está em monitoramento e possui revisão prevista para as próximas duas semanas:</p>
                <ul>
                    <li><b>Risco:</b> #{r_id} - {r.get('evento')}</li>
                    <li><b>Unidade / Gestor:</b> {r.get('unidade')} | {r.get('gestor_risco')}</li>
                    <li><b>Periodicidade:</b> {r.get('periodicidade_revisao') or 'Não informada'}</li>
                    <li><b>Data Prevista:</b> <b>{dt_fmt}</b></li>
                </ul>
                <p>Acesse o <b>SIGER</b> em <i>Gestão de Riscos &gt; Reavaliação do Nível de Risco</i> para registrar a nova avaliação.</p>
            </div>
            """
            sucesso, msg = enviar_email_notificacao_siger(destinatarios, assunto, corpo_html)
            if sucesso:
                enviados += 1
                supabase.table("configuracoes").upsert({"chave": chave_ctrl, "valor": prox_rev_str}, on_conflict="chave").execute()
                registrar_log_auditoria(
                    acao="ALERTA_REVISAO_EMAIL",
                    detalhes=f"Alerta de revisão (venc. {dt_fmt}) do Risco #{r_id} enviado para: {', '.join(destinatarios)}",
                    unidade_sigla=r.get("unidade")
                )
            else:
                erros.append(f"Risco #{r_id}: {msg}")

        # PARTE B: PRAZO DE AÇÕES DE TRATAMENTO
        res_acoes = supabase.table("acoes_tratamento")\
            .select("risco_id, numero_sequencial, acao, unidade_responsavel, nome_responsavel_implementacao, previsao_data_conclusao, status_acao, riscos(evento)")\
            .not_.in_("status_acao", ["Concluída", "Cancelada", "Devolvida"])\
            .not_.is_("previsao_data_conclusao", "null")\
            .execute()

        for ac in (res_acoes.data or []):
            r_id = ac["risco_id"]
            seq = ac["numero_sequencial"]
            dt_conc_str = str(ac.get("previsao_data_conclusao"))[:10]
            try:
                dt_conc = datetime.strptime(dt_conc_str, "%Y-%m-%d").date()
            except ValueError:
                continue

            if not (data_inicio_janela <= dt_conc <= data_fim_janela):
                continue

            chave_ctrl = f"alerta_prazo_acao_{r_id}_{seq}"
            if not forcar_envio and alertas_registrados.get(chave_ctrl) == dt_conc_str:
                continue

            resp_ac = ac.get("nome_responsavel_implementacao")
            unid_ac = ac.get("unidade_responsavel")
            destinatarios = obter_emails_unidade_ou_usuario(
                unidade_sigla=unid_ac,
                nome_usuario=None if resp_ac == "Toda a Unidade" else resp_ac
            )
            if not destinatarios:
                erros.append(f"Risco #{r_id} / Ação {seq}: nenhum e-mail encontrado.")
                continue

            dt_fmt = formatar_data_br(dt_conc_str)
            evento_txt = (ac.get("riscos") or {}).get("evento", "-")
            assunto = f"⏰ [SIGER] Alerta de Prazo de Ação - Risco #{r_id} / Ação {seq} (Venc. {dt_fmt})"
            corpo_html = f"""
            <div style="font-family: Arial, sans-serif; color: #333;">
                <h3 style="color: #002147;">⏰ Lembrete de Prazo de Ação de Tratamento</h3>
                <p>Olá,</p>
                <p>A ação de tratamento abaixo possui previsão de conclusão nas próximas duas semanas:</p>
                <ul>
                    <li><b>Risco Vinculado:</b> #{r_id} - {evento_txt}</li>
                    <li><b>Ação nº {seq}:</b> {ac.get('acao')}</li>
                    <li><b>Unidade / Responsável:</b> {unid_ac} | {resp_ac}</li>
                    <li><b>Previsão de Conclusão:</b> <b>{dt_fmt}</b></li>
                </ul>
                <p>Acesse a <b>Caixa de Entrada</b> do SIGER para registrar o andamento ou conclusão da ação.</p>
            </div>
            """
            sucesso, msg = enviar_email_notificacao_siger(destinatarios, assunto, corpo_html)
            if sucesso:
                enviados += 1
                supabase.table("configuracoes").upsert({"chave": chave_ctrl, "valor": dt_conc_str}, on_conflict="chave").execute()
                registrar_log_auditoria(
                    acao="ALERTA_PRAZO_ACAO_EMAIL",
                    detalhes=f"Alerta de prazo (venc. {dt_fmt}) da Ação #{seq} (Risco #{r_id}) enviado para: {', '.join(destinatarios)}",
                    unidade_sigla=unid_ac
                )
            else:
                erros.append(f"Risco #{r_id} / Ação {seq}: {msg}")

        # 3. Marca a semana atual como processada
        if not forcar_envio:
            supabase.table("configuracoes").upsert({
                "chave": "ultima_semana_varredura_alertas",
                "valor": semana_atual_chave
            }, on_conflict="chave").execute()

    except Exception as e:
        erros.append(f"Falha na varredura semanal de alertas: {str(e)}")

    return enviados, erros

# Importação dos cálculos gerenciais e operacionais do SIGER
from calculos_siger import (
    calcular_situacao_revisao_risco,
    calcular_situacao_prazo_acao,
    calcular_iet,
    calcular_icp,
    calcular_itr,
    calcular_iar_risco,
    calcular_exposicao_agregada,
    buscar_dados_contratos_ufsm_comprasgov
)

# ---------------------------------------------------------
# CONEXÃO COM SUPABASE
# ---------------------------------------------------------
@st.cache_resource
def init_supabase():
    url = st.secrets["SUPABASE_URL"].strip().rstrip('/')
    if url.endswith("/rest/v1"):
        url = url[:-8]
    key = st.secrets["SUPABASE_KEY"].strip()
    return create_client(url, key)

supabase = init_supabase()

import threading

@st.cache_resource
def obter_estado_sync_pncp():
    return {
        "rodando": False,
        "concluido": False,
        "sucesso": None,
        "progresso": "",
        "mensagem": ""
    }

def executar_sync_pncp_background(integracao_id, usuario_id, usuario_nome, usuario_email, unidade_sigla):
    estado = obter_estado_sync_pncp()
    estado["rodando"] = True
    estado["concluido"] = False
    estado["progresso"] = "Iniciando consulta ao PNCP..."
    estado["mensagem"] = ""

    try:
        # Instancia cliente isolado na thread para evitar concorrência HTTP com a navegação do usuário
        url_sb = st.secrets["SUPABASE_URL"].strip().rstrip('/')
        if url_sb.endswith("/rest/v1"):
            url_sb = url_sb[:-8]
        supabase_bg = create_client(url_sb, st.secrets["SUPABASE_KEY"].strip())

        sucesso, quantidade_contratos, valor_global_total, msg = buscar_dados_contratos_ufsm_comprasgov(
            callback_progresso=lambda txt: estado.update({"progresso": txt})
        )

        if not sucesso:
            estado["sucesso"] = False
            estado["mensagem"] = msg
            return

        valor_global_formatado = (
            f"R$ {valor_global_total:,.2f}"
            .replace(",", "X")
            .replace(".", ",")
            .replace("X", ".")
        )

        ticket_medio = (
            valor_global_total / quantidade_contratos
            if quantidade_contratos > 0
            else 0
        )

        ticket_medio_formatado = (
            f"R$ {ticket_medio:,.2f}"
            .replace(",", "X")
            .replace(".", ",")
            .replace("X", ".")
        )

        data_medicao = datetime.now(timezone.utc).isoformat()

        # 1. Grava a medição na tabela historico_kri
        supabase_bg.table("historico_kri").insert({
            "integracao_id": integracao_id,
            "valor_principal": quantidade_contratos,
            "valor_secundario": valor_global_total,
            "data_medicao": data_medicao
        }).execute()

        # 2. Atualiza os dados da integração
        dados_compartilhados = (
            f"{quantidade_contratos}|"
            f"{valor_global_formatado}|"
            f"{ticket_medio_formatado}"
        )

        supabase_bg.table("integracoes_sistemas").update({
            "dados_compartilhados": dados_compartilhados,
            "ultima_sincronizacao": data_medicao
        }).eq("id", integracao_id).execute()

        # 3. Log de auditoria
        try:
            fuso_br = timezone(timedelta(hours=-3))
            supabase_bg.table("logs_auditoria").insert({
                "usuario_id": usuario_id,
                "usuario_nome": usuario_nome,
                "usuario_email": usuario_email,
                "unidade_sigla": unidade_sigla,
                "acao": "SINCRONIZACAO_KRI_PNCP",
                "detalhes": (
                    f"Sincronização de contratos vigentes realizada via PNCP/Compras.gov (UFSM). "
                    f"Contratos: {quantidade_contratos}, Valor Total: {valor_global_formatado}, Ticket Médio: {ticket_medio_formatado}"
                ),
                "ip_origem": "background-worker",
                "data_hora": datetime.now(fuso_br).isoformat()
            }).execute()
        except Exception:
            pass

        estado["sucesso"] = True
        estado["mensagem"] = (
            f"Sincronização concluída! Contratos vigentes: {int(quantidade_contratos)} | "
            f"Valor Total: {valor_global_formatado} | Ticket Médio: {ticket_medio_formatado}. ({msg})"
        )

    except Exception as e:
        estado["sucesso"] = False
        estado["mensagem"] = f"Erro durante a sincronização com o PNCP: {e}"
    finally:
        estado["rodando"] = False
        estado["concluido"] = True

# ---------------------------------------------------------
# HELPER REGISTRADOR DE CONTROLE DE ACESSOS
# ---------------------------------------------------------
def registrar_log_auditoria(acao, detalhes, unidade_sigla=None):
    """
    Registra um evento de auditoria na tabela logs_auditoria no Supabase.
    Capta automaticamente os dados do usuário logado e IP de origem.
    """
    try:
        usr_logado = st.session_state.get("usuario_logado") or {}
        
        usr_id = usr_logado.get("id")
        usr_nome = usr_logado.get("nome", "Sistema / Anônimo")
        usr_email = usr_logado.get("email", "sistema@siger.local")
        unidade_usr = unidade_sigla or usr_logado.get("unidade")

        ip_origem = "127.0.0.1"
        if hasattr(st, "context") and hasattr(st.context, "headers"):
            ip_origem = st.context.headers.get("X-Forwarded-For", st.context.headers.get("Host", "127.0.0.1")).split(",")[0]

        fuso_br = timezone(timedelta(hours=-3))
        data_hora_br = datetime.now(fuso_br).isoformat()

        payload = {
            "usuario_id": usr_id,
            "usuario_nome": usr_nome,
            "usuario_email": usr_email,
            "unidade_sigla": unidade_usr,
            "acao": acao,
            "detalhes": detalhes,
            "ip_origem": ip_origem,
            "data_hora": data_hora_br
        }

        supabase.table("logs_auditoria").insert(payload).execute()
    except Exception as e_log:
        print(f"⚠️ Falha ao gravar log de auditoria ({acao}): {e_log}")

# ---------------------------------------------------------
# ARQUITETURA GENÉRICA DE INTEGRAÇÕES & KRI
# ---------------------------------------------------------
DB_LOCAL_BUFFER = "buffer_integracoes.db"

def preparar_buffer_local():
    """Cria/Zera a tabela_temporaria_integracao local (buffer agnóstico no SQLite)."""
    conn = sqlite3.connect(DB_LOCAL_BUFFER)
    cursor = conn.cursor()
    cursor.execute("DROP TABLE IF EXISTS tabela_temporaria_integracao")
    cursor.execute("""
        CREATE TABLE tabela_temporaria_integracao (
            id TEXT PRIMARY KEY,
            campo1 TEXT, -- Ex: N° Contrato / Empenho / Matrícula
            campo2 TEXT, -- Ex: Valor Global / Status
            campo3 TEXT, -- Ex: Data Inicial Vigência
            campo4 TEXT, -- Ex: Data Final Vigência
            campo5 TEXT, -- Ex: Categoria Processo
            campo6 TEXT, -- Ex: Unidade Gestora / Centro
            data_carga TEXT
        )
    """)
    conn.commit()
    conn.close()

def carregar_pncp_no_buffer_local():
    """Ingestão bruta de dados do PNCP para a tabela temporária local sem filtros analíticos."""
    preparar_buffer_local()
    
    fuso_br = timezone(timedelta(hours=-3))
    agora = datetime.now(fuso_br)
    hoje_dt = agora.date()
    
    dt_inicio_pncp = (hoje_dt - timedelta(days=365)).strftime("%Y%m%d")
    dt_hoje_pncp = hoje_dt.strftime("%Y%m%d")
    cnpj_ufsm = "95591764000105"
    
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "accept": "application/json"
    }
    
    conn = sqlite3.connect(DB_LOCAL_BUFFER)
    cursor = conn.cursor()
    
    pagina = 1
    total_paginas = 1
    registros_carregados = 0
    
    try:
        while pagina <= total_paginas:
            url_api = f"https://pncp.gov.br/api/consulta/v1/contratos?dataInicial={dt_inicio_pncp}&dataFinal={dt_hoje_pncp}&cnpjOrgao={cnpj_ufsm}&pagina={pagina}&tamanhoPagina=500"
            response = requests.get(url_api, headers=headers, timeout=15)
            
            if response.status_code != 200:
                break
                
            dados = response.json()
            if pagina == 1:
                total_paginas = dados.get("totalPaginas", 1)
                
            itens = dados.get("data", [])
            if not itens:
                break
                
            for item in itens:
                item_id = str(item.get("numeroControlePNCP") or f"{item.get('numeroContratoEmpenho')}_{item.get('anoContrato')}")
                empenho = str(item.get("numeroContratoEmpenho", "S/N"))
                valor = str(item.get("valorGlobal") or item.get("valorInicial") or "0.0")
                dt_ini = str(item.get("dataVigenciaInicio") or "")
                dt_fim = str(item.get("dataVigenciaFim") or "")
                cat = str((item.get("categoriaProcesso") or {}).get("nome") or "")
                unid = str((item.get("unidadeOrgao") or {}).get("codigoUnidade") or "")
                
                cursor.execute("""
                    INSERT OR REPLACE INTO tabela_temporaria_integracao 
                    (id, campo1, campo2, campo3, campo4, campo5, campo6, data_carga)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (item_id, empenho, valor, dt_ini, dt_fim, cat, unid, agora.isoformat()))
                
                registros_carregados += 1
                
            pagina += 1
            
        conn.commit()
        conn.close()
        return True, registros_carregados, "Carga bruta no buffer concluída com sucesso."
    except Exception as e:
        conn.close()
        return False, 0, f"Erro na carga do buffer local: {e}"

def processar_kri_e_salvar_supabase(integracao_id=1):
    """
    Calcula as métricas numéricas puras a partir da tabela_temporaria_integracao
    e persiste o snapshot na tabela historico_kri no Supabase.
    """
    fuso_br = timezone(timedelta(hours=-3))
    agora = datetime.now(fuso_br)
    hoje_dt = agora.date()
    
    conn = sqlite3.connect(DB_LOCAL_BUFFER)
    df = pd.read_sql_query("SELECT * FROM tabela_temporaria_integracao", conn)
    conn.close()
    
    if df.empty:
        return False, 0.0, 0.0, "Tabela temporária de integração está vazia."
        
    df['valor_num'] = pd.to_numeric(df['campo2'], errors='coerce').fillna(0.0)
    df['dt_ini_clean'] = pd.to_datetime(df['campo3'].str[:10], errors='coerce').dt.date
    df['dt_fim_clean'] = pd.to_datetime(df['campo4'].str[:10], errors='coerce').dt.date
    
    # Regra de Vigência Ativa em Tempo Real
    cond_vigente = (
        (df['dt_ini_clean'] <= hoje_dt) & 
        ((df['dt_fim_clean'] >= hoje_dt) | (df['dt_fim_clean'].isna()))
    )
    
    df_vigentes = df[cond_vigente]
    
    # 1. Métrica Principal: Número de Contratos Vigentes
    qtd_contratos = float(len(df_vigentes))
    
    # 2. Métrica Secundária: Montante Financeiro Total Vigente
    valor_total = float(df_vigentes['valor_num'].sum())
    
    try:
        payload = {
            "integracao_id": integracao_id,
            "valor_principal": qtd_contratos,
            "valor_secundario": valor_total,
            "data_medicao": agora.isoformat()
        }
        
        supabase.table("historico_kri").insert(payload).execute()
        
        # Limpa o buffer local após a gravação
        preparar_buffer_local()
        
        return True, qtd_contratos, valor_total, "Métricas numéricas gravadas com sucesso no Supabase!"
    except Exception as e:
        return False, 0.0, 0.0, f"Erro ao gravar no Supabase: {e}"

# ---------------------------------------------------------
# CARREGAMENTO DINÂMICO DA IDENTIDADE VISUAL & FAVICON
# ---------------------------------------------------------
url_logo_siger = None
url_logo_reduzido = None
url_logo_instituicao = None

try:
    res_siger = supabase.table("configuracoes").select("valor").eq("chave", "url_logo_siger").execute()
    if res_siger.data and len(res_siger.data) > 0:
        url_logo_siger = res_siger.data[0]["valor"]

    res_red = supabase.table("configuracoes").select("valor").eq("chave", "url_logo_reduzido").execute()
    if res_red.data and len(res_red.data) > 0:
        url_logo_reduzido = res_red.data[0]["valor"]
        
    res_inst = supabase.table("configuracoes").select("valor").eq("chave", "url_logo_instituicao").execute()
    if res_inst.data and len(res_inst.data) > 0:
        url_logo_instituicao = res_inst.data[0]["valor"]
except Exception:
    pass

if url_logo_reduzido:
    favicon_app = url_logo_reduzido
elif url_logo_siger:
    favicon_app = url_logo_siger
elif os.path.exists("logo.png"):
    favicon_app = "logo.png"
else:
    favicon_app = "🛡"

# ---------------------------------------------------------
# CONFIGURAÇÃO DE PÁGINA E ESTILOS CSS
# ---------------------------------------------------------
st.set_page_config(
    page_title="SIGER - Sistema de Gestão de Riscos", 
    page_icon=favicon_app,
    layout="wide"
)

st.markdown("""
    <style>
    section[data-testid="stSidebar"] {
        padding-top: 0rem !important;
    }
    section[data-testid="stSidebar"] > div:first-child {
        padding-top: 0.2rem !important;
        padding-left: 0.6rem !important;
        padding-right: 0.6rem !important;
    }
    div[data-testid="stSidebarUserContent"] {
        padding-top: 0rem !important;
    }

    section[data-testid="stSidebar"] div[data-testid="stImage"] {
        margin-top: 0rem !important;
        margin-bottom: 0rem !important;
        padding-top: 0rem !important;
    }

    section[data-testid="stSidebar"] hr {
        margin-top: 0.4rem !important;
        margin-bottom: 0.4rem !important;
    }
    
    section[data-testid="stSidebar"] h3 {
        padding-top: 0rem !important;
        margin-top: 0rem !important;
        margin-bottom: 0.3rem !important;
    }
    
    /* Cabeçalhos dos Expanders na Sidebar */
    section[data-testid="stSidebar"] div[data-testid="stExpander"] details summary {
        background-color: #002147 !important;
        color: #ffffff !important;
        border-radius: 6px !important;
        padding: 8px 12px !important;
        font-weight: bold !important;
        margin-bottom: 4px !important;
        border: 1px solid #001733 !important;
        transition: background-color 0.3s ease;
    }
    
    section[data-testid="stSidebar"] div[data-testid="stExpander"] details summary:hover {
        background-color: #003366 !important;
        color: #ffffff !important;
        cursor: pointer;
    }

    section[data-testid="stSidebar"] div[data-testid="stExpander"] details summary p,
    section[data-testid="stSidebar"] div[data-testid="stExpander"] details summary svg {
        color: #ffffff !important;
        fill: #ffffff !important;
    }

    /* Botões Início e Caixa de Entrada */
    .btn-inicio-sidebar button {
        background-color: #002147 !important;
        color: #ffffff !important;
        font-weight: bold !important;
        border-radius: 6px !important;
        padding: 8px 12px !important;
        margin-bottom: 4px !important;
        width: 100% !important;
        border: 1px solid #001733 !important;
    }
    .btn-inicio-sidebar button:hover {
        background-color: #003366 !important;
        color: #ffffff !important;
    }

    /* Regra geral para o container dos botões da Sidebar */
    section[data-testid="stSidebar"] div.stButton > button {
        display: flex !important;
        justify-content: flex-start !important;
        align-items: center !important;
    }

    /* Botões do Menu Interno (dentro dos Expanders) */
    section[data-testid="stSidebar"] div[data-testid="stExpander"] div.stButton > button {
        width: calc(100% - 20px) !important;
        margin-left: 20px !important;
        border: none !important;
        background-color: #f8f9fa !important;
        color: #333333 !important;
        padding: 6px 10px !important;
        margin-top: 2px !important;
        margin-bottom: 2px !important;
        border-radius: 4px !important;
        border-left: 3px solid #002147 !important;
    }

    section[data-testid="stSidebar"] div[data-testid="stExpander"] div.stButton > button:hover {
        background-color: #e2e8f0 !important;
        color: #002147 !important;
        font-weight: bold !important;
        border-left: 4px solid #003366 !important;
    }

    /* REGRA CHAVE: Força o alinhamento à esquerda em todos os elementos de texto internos do Streamlit */
    section[data-testid="stSidebar"] div.stButton > button * {
        text-align: left !important;
        justify-content: flex-start !important;
        margin-left: 0 !important;
        width: 100% !important;
    }
    
    section[data-testid="stSidebar"] div[data-testid="stExpander"] {
        border: none !important;
        box-shadow: none !important;
    }
    
    .texto-justificado {
        text-align: justify !important;
        text-justify: inter-word !important;
        line-height: 1.6;
    }

    /* ESTILOS DA TIMELINE */
    .timeline-item {
        border-left: 3px solid #002147;
        padding-left: 15px;
        margin-left: 10px;
        margin-bottom: 15px;
        position: relative;
    }
    .timeline-item::before {
        content: '●';
        color: #002147;
        position: absolute;
        left: -8px;
        top: -2px;
        font-size: 14px;
    }
    .timeline-header {
        font-weight: bold;
        color: #002147;
        font-size: 0.95rem;
    }
    .timeline-date {
        color: #666;
        font-size: 0.8rem;
    }
    .timeline-body {
        margin-top: 5px;
        font-size: 0.9rem;
        background-color: #f8f9fa;
        padding: 8px 12px;
        border-radius: 4px;
    }

    /* ESTILOS DA MATRIZ DE RISCO 5X5 */
    .risk-matrix-table {
        width: 100%;
        border-collapse: collapse;
        text-align: center;
        font-size: 0.82rem;
        table-layout: fixed;
    }
    .risk-matrix-table td, .risk-matrix-table th {
        border: 2px solid #ffffff;
        padding: 8px 4px;
        height: 52px;
        vertical-align: middle;
    }
    .risk-matrix-table th {
        font-size: 0.72rem;
        line-height: 1.15;
        font-weight: 700;
        color: #1e293b;
        background-color: #f8fafc;
    }
    .risk-matrix-table th.row-header {
        text-align: center;
        padding-right: 8px;
    }
    .cell-green { background-color: #28a745; color: white; font-weight: bold; }
    .cell-yellow { background-color: #ffc107; color: #333; font-weight: bold; }
    .cell-orange { background-color: #fd7e14; color: white; font-weight: bold; }
    .cell-red { background-color: #dc3545; color: white; font-weight: bold; }
    .cell-selected {
        outline: 4px solid #002147 !important;
        outline-offset: -4px;
        box-shadow: inset 0 0 10px rgba(0,0,0,0.6);
    }
    .risk-pin {
        background-color: #ffffff;
        color: #002147;
        border-radius: 12px;
        padding: 3px 6px;
        font-weight: 900;
        font-size: 0.78rem;
        display: inline-block;
        box-shadow: 0px 2px 4px rgba(0,0,0,0.3);
    }
    </style>
""", unsafe_allow_html=True)

TIPOS_UNIDADE_OPCOES = [
    "Administração Central",
    "Unidade Acadêmica",
    "Pró-Reitoria",
    "Diretoria"
]

# ---------------------------------------------------------
# AUTENTICAÇÃO E SESSÃO DO USUÁRIO
# ---------------------------------------------------------
if "usuario_logado" not in st.session_state:
    st.session_state.usuario_logado = None

def verificar_senha(senha_fornecida, senha_hash):
    try:
        return bcrypt.checkpw(senha_fornecida.encode('utf-8'), senha_hash.encode('utf-8'))
    except Exception:
        return False

def gerar_hash_senha(senha):
    return bcrypt.hashpw(senha.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')

def realizar_login(email, senha):
    try:
        res = supabase.table("usuarios")\
            .select("*, perfis(id, nome, permissoes_json)")\
            .eq("email", email.strip().lower())\
            .eq("ativo", True)\
            .execute()
        
        if res.data and len(res.data) > 0:
            usr = res.data[0]
            hash_bd = usr.get("senha_hash")
            if verificar_senha(senha, hash_bd):
                dados_perf = usr.get("perfis") or {}
                st.session_state.usuario_logado = {
                    "id": usr["id"],
                    "nome": usr["nome"],
                    "email": usr["email"],
                    "unidade": usr.get("unidade_sigla"),
                    "perfil_id": usr.get("perfil_id"),
                    "perfil": dados_perf.get("nome", "Leitor"),
                    "permissoes": dados_perf.get("permissoes_json") or {}
                }
                
                # Registra o acesso no Controle de Acessos via Helper
                registrar_log_auditoria("LOGIN", f"Login realizado com sucesso no SIGER.")

                return True, "Login realizado com sucesso!"

            else:
                return False, "Senha incorreta."
        return False, "Usuário não encontrado ou inativo."
    except Exception as e:
        return False, f"Erro na conexão de autenticação: {e}"

def recarregar_permissoes_usuario_logado():
    """Recarrega dinamicamente do banco as permissões do usuário atual caso tenham sido alteradas"""
    if st.session_state.usuario_logado and st.session_state.usuario_logado.get("perfil_id"):
        try:
            p_id = st.session_state.usuario_logado["perfil_id"]
            res = supabase.table("perfis").select("nome, permissoes_json").eq("id", p_id).execute()
            if res.data:
                p_data = res.data[0]
                st.session_state.usuario_logado["perfil"] = p_data.get("nome")
                st.session_state.usuario_logado["permissoes"] = p_data.get("permissoes_json") or {}
        except Exception:
            pass

import random

def tela_login():
    col_c1, col_c2, col_c3 = st.columns([1, 1.2, 1])
    with col_c2:
        st.write("")
        st.write("")
        if url_logo_siger:
            st.image(url_logo_siger, use_container_width=True)
        else:
            st.title("🛡️ SIGER")
        
        st.subheader("Acesso ao Sistema")
        
        tab_login, tab_esqueci = st.tabs(["🔑 Entrar", "❓ Esqueci Minha Senha"])
        
        # ---------------------------------------------------------
        # ABA 1: LOGIN TRADICIONAL
        # ---------------------------------------------------------
        with tab_login:
            with st.form("form_login"):
                email_input = st.text_input("E-mail institucional", placeholder="usuario@instituicao.edu.br")
                senha_input = st.text_input("Senha", type="password")
                btn_entrar = st.form_submit_button("🔑 Entrar no Sistema", use_container_width=True)
                
                if btn_entrar:
                    if not email_input or not senha_input:
                        st.warning("Preencha todos os campos para continuar.")
                    else:
                        sucesso, msg = realizar_login(email_input, senha_input)
                        if sucesso:
                            st.success(msg)
                            st.rerun()
                        else:
                            st.error(msg)

        # ---------------------------------------------------------
        # ABA 2: RECUPERAÇÃO SEGURA COM CÓDIGO DE VERIFICAÇÃO (OTP)
        # ---------------------------------------------------------
        with tab_esqueci:
            st.caption("Insira seu e-mail para receber um código de verificação antes de redefinir sua senha.")
            
            if "recup_passo" not in st.session_state:
                st.session_state.recup_passo = 1
            if "recup_codigo_gerado" not in st.session_state:
                st.session_state.recup_codigo_gerado = None
            if "recup_email_alvo" not in st.session_state:
                st.session_state.recup_email_alvo = None

            # ETAPA 1: SOLICITAR CÓDIGO POR E-MAIL
            if st.session_state.recup_passo == 1:
                with st.form("form_solicitar_codigo_recup"):
                    email_solicit = st.text_input("E-mail institucional cadastrado*", placeholder="usuario@instituicao.edu.br")
                    btn_enviar_cod = st.form_submit_button("📩 Enviar Código de Verificação", use_container_width=True)
                    
                    if btn_enviar_cod:
                        if not email_solicit.strip():
                            st.warning("Por favor, informe seu e-mail cadastrado.")
                        else:
                            email_clean = email_solicit.strip().lower()
                            try:
                                res_u = supabase.table("usuarios").select("id, nome").eq("email", email_clean).eq("ativo", True).execute()
                                if res_u.data:
                                    codigo_otp = str(random.randint(100000, 999999))
                                    st.session_state.recup_codigo_gerado = codigo_otp
                                    st.session_state.recup_email_alvo = email_clean
                                    
                                    assunto = "🔐 [SIGER] Código de Verificação para Redefinição de Senha"
                                    corpo_html = f"""
                                    <h3>Solicitação de Redefinição de Senha - SIGER</h3>
                                    <p>Olá, <b>{res_u.data[0]['nome']}</b>,</p>
                                    <p>Seu código de verificação para redefinir a senha é:</p>
                                    <h2 style="color: #002147; letter-spacing: 4px;">{codigo_otp}</h2>
                                    <p>Se você não solicitou a alteração, ignore este e-mail.</p>
                                    """

                                    sucesso_envio, msg_erro_envio = enviar_email_notificacao_siger([email_clean], assunto, corpo_html)
                                    
                                    if sucesso_envio:
                                        st.session_state.recup_passo = 2
                                        st.success("✅ Código de verificação enviado para o seu e-mail!")
                                        st.rerun()
                                    else:
                                        st.error(f"⚠️ Falha ao enviar e-mail: {msg_erro_envio}")

                                else:
                                    st.error("E-mail não encontrado ou usuário inativo.")
                            except Exception as e:
                                st.error(f"Erro ao processar solicitação: {e}")

            # ETAPA 2: VALIDAR CÓDIGO E DEFINIR NOVA SENHA
            elif st.session_state.recup_passo == 2:
                st.info(f"📧 Código enviado para: **{st.session_state.recup_email_alvo}**")
                
                with st.form("form_confirmar_codigo_recup"):
                    codigo_input = st.text_input("Digite o Código de 6 dígitos recebido por e-mail*", max_chars=6)
                    nova_senha_recup = st.text_input("Nova Senha*", type="password")
                    confirma_senha_recup = st.text_input("Confirme a Nova Senha*", type="password")
                    
                    btn_confirmar_reset = st.form_submit_button("🔄 Alterar Senha", use_container_width=True)
                    
                    if btn_confirmar_reset:
                        if not codigo_input or not nova_senha_recup or not confirma_senha_recup:
                            st.warning("Preencha todos os campos do formulário.")
                        elif codigo_input.strip() != st.session_state.recup_codigo_gerado:
                            st.error("❌ Código de verificação incorreto. Verifique sua caixa de entrada.")
                        elif nova_senha_recup != confirma_senha_recup:
                            st.error("A nova senha e a confirmação não conferem.")
                        elif len(nova_senha_recup) < 6:
                            st.warning("A nova senha deve ter pelo menos 6 caracteres.")
                        else:
                            try:
                                hash_nova = gerar_hash_senha(nova_senha_recup)
                                supabase.table("usuarios").update({"senha_hash": hash_nova}).eq("email", st.session_state.recup_email_alvo).execute()
                                
                                st.session_state.recup_passo = 1
                                st.session_state.recup_codigo_gerado = None
                                st.session_state.recup_email_alvo = None
                                
                                st.success("🎉 Senha alterada com sucesso! Você já pode realizar o login.")
                            except Exception as e:
                                st.error(f"Erro ao atualizar senha no banco: {e}")

                if st.button("⬅️ Cancelar / Reenviar para outro e-mail", use_container_width=True):
                    st.session_state.recup_passo = 1
                    st.session_state.recup_codigo_gerado = None
                    st.session_state.recup_email_alvo = None
                    st.rerun()

# Bloqueia aplicação caso não esteja autenticado
if not st.session_state.usuario_logado:
    tela_login()
    st.stop()

# Atualiza dinamicamente as permissões do usuário em cada recarga
recarregar_permissoes_usuario_logado()

# Dispara varredura semanal automática (1x por semana no primeiro acesso da instituição)
if "alertas_semanais_verificados" not in st.session_state:
    st.session_state.alertas_semanais_verificados = True
    try:
        verificar_e_enviar_alertas_semanais(forcar_envio=False)
    except Exception:
        pass

# Exibe aviso imediato na tela se algum item foi salvo/reativado com prazo <= 14 dias
if "alerta_prazo_curto" in st.session_state:
    st.warning(st.session_state.pop("alerta_prazo_curto"))

estado_pncp = obter_estado_sync_pncp()
if estado_pncp["rodando"]:
    col_p1, col_p2 = st.columns([6, 1])
    with col_p1:
        st.info(f"⏳ **Sincronização PNCP rodando em segundo plano...** ({estado_pncp['progresso']}) — Pode navegar normalmente pelo sistema.")
    with col_p2:
        if st.button("🔄 Ver status", key="btn_status_pncp", use_container_width=True):
            st.rerun()
elif estado_pncp["concluido"]:
    col_p1, col_p2 = st.columns([6, 1])
    with col_p1:
        if estado_pncp["sucesso"]:
            st.success(f"✅ {estado_pncp['mensagem']}")
        else:
            st.error(f"⚠️ {estado_pncp['mensagem']}")
    with col_p2:
        if st.button("✖ Fechar", key="btn_fechar_pncp", use_container_width=True):
            estado_pncp["concluido"] = False
            st.rerun()

# ---------------------------------------------------------
# HELPER DE PERMISSÕES (RBAC DINÂMICO)
# ---------------------------------------------------------
usr_atual = st.session_state.usuario_logado
perfil_usr = usr_atual.get("perfil", "Leitor")
is_admin = perfil_usr == "Admin"
is_gestor = perfil_usr in ["Admin", "Gestor"]

def pode(modulo, acao="acesso"):
    """
    Verifica se o usuário logado possui a permissão especificada.
    Administradores têm acesso irrestrito por padrão.
    """
    if is_admin:
        return True
    
    permissoes = usr_atual.get("permissoes") or {}
    perm_modulo = permissoes.get(modulo) or {}
    
    return bool(perm_modulo.get(acao, False))

# ---------------------------------------------------------
# FUNÇÕES DE EXPORTAÇÃO (EXCEL E PDF NATIVO)
# ---------------------------------------------------------
def obter_dados_atuais_risco(risco_obj, df_hist_eval):
    """Retorna os dados do risco considerando a reavaliação mais recente do histórico, se existir."""
    prob = risco_obj.get("probabilidade") or 1
    imp = risco_obj.get("impacto") or 1
    nivel = risco_obj.get("nivel_risco") or (prob * imp)

    if isinstance(df_hist_eval, pd.DataFrame) and not df_hist_eval.empty:
        col_dt = None
        if "created_at" in df_hist_eval.columns:
            col_dt = "created_at"
        elif "data_avaliacao" in df_hist_eval.columns:
            col_dt = "data_avaliacao"

        if col_dt and col_dt in df_hist_eval.columns:
            try:
                df_hist_ord = df_hist_eval.sort_values(by=col_dt, ascending=False)
                ultima_eval = df_hist_ord.iloc[0]
                prob = ultima_eval.get("probabilidade", prob)
                imp = ultima_eval.get("impacto", imp)
                nivel = ultima_eval.get("nivel_risco", nivel)
            except Exception as e:
                print(f"Aviso ao ordenar histórico para PDF/Excel: {e}")

    return prob, imp, nivel

def gerar_excel_acompanhamento_risco(risco_obj, df_ac_mon, df_hist_eval):
    prob_atual, imp_atual, nivel_atual = obter_dados_atuais_risco(risco_obj, df_hist_eval)
    output = io.BytesIO()
    
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df_resumo = pd.DataFrame([{
            "ID do Risco": risco_obj.get("id"),
            "Evento de Risco": risco_obj.get("evento"),
            "Unidade": risco_obj.get("unidade"),
            "Gestor do Risco": risco_obj.get("gestor_risco"),
            "Causa": risco_obj.get("causa"),
            "Consequência": risco_obj.get("consequencia"),
            "Probabilidade Atual": prob_atual,
            "Impacto Atual": imp_atual,
            "Nível do Risco Atual": nivel_atual,
            "Situação/Status": risco_obj.get("situacao_status"),
            "Data de Identificação": risco_obj.get("data_identificacao"),
            "Periodicidade": risco_obj.get("periodicidade_revisao"),
            "Próxima Revisão": risco_obj.get("proxima_revisao") or risco_obj.get("data_proxima_revisao")
        }])
        df_resumo.to_excel(writer, sheet_name="Resumo do Risco", index=False)

        if not df_ac_mon.empty:
            df_ac_export = df_ac_mon.copy()
            colunas_renomear = {
                "numero_sequencial": "Ação nº",
                "acao": "Descrição da Ação",
                "carater_acao": "Caráter",
                "nome_responsavel_implementacao": "Responsável",
                "status_acao": "Status",
                "percentual_execucao": "% Execução",
                "previsao_data_inicio": "Início Previsto",
                "previsao_data_conclusao": "Conclusão Prevista",
                "como_sera_implementada": "Como Será Implementada"
            }
            cols_existentes = [c for c in colunas_renomear.keys() if c in df_ac_export.columns]
            df_ac_export = df_ac_export[cols_existentes].rename(columns=colunas_renomear)
            df_ac_export.to_excel(writer, sheet_name="Ações de Tratamento", index=False)

        if not df_hist_eval.empty:
            df_hist_export = df_hist_eval.copy()
            df_hist_export.to_excel(writer, sheet_name="Histórico de Avaliações", index=False)

    return output.getvalue()

def gerar_relatorio_pdf_risco(risco_obj, df_hist_eval, df_ac_mon=None):
    if df_ac_mon is None:
        df_ac_mon = pd.DataFrame()

    prob_atual, imp_atual, nivel_atual = obter_dados_atuais_risco(risco_obj, df_hist_eval)
    
    pdf = FPDF()
    pdf.set_margins(15, 15, 15)
    pdf.add_page()
    pdf.set_auto_page_break(auto=True, margin=15)
    
    pdf.set_font("Helvetica", "B", 16)
    pdf.set_text_color(0, 33, 71)
    pdf.cell(0, 10, f"SIGER - Relatorio de Risco #{risco_obj.get('id')}", new_x="LMARGIN", new_y="NEXT", align="L")
    pdf.ln(2)

    pdf.set_font("Helvetica", "B", 11)
    pdf.set_fill_color(242, 244, 247)
    pdf.set_text_color(0, 0, 0)
    
    evento_txt = str(risco_obj.get("evento", "")).encode('latin-1', 'replace').decode('latin-1')
    pdf.multi_cell(0, 7, f"Evento: {evento_txt}", fill=True, new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)

    pdf.set_font("Helvetica", "", 10)
    unid_txt = str(risco_obj.get('unidade', '')).encode('latin-1', 'replace').decode('latin-1')
    gestor_txt = str(risco_obj.get('gestor_risco', '')).encode('latin-1', 'replace').decode('latin-1')
    
    pdf.cell(0, 6, f"Unidade Responsavel: {unid_txt} | Gestor: {gestor_txt}", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 6, f"Probabilidade Atual: {prob_atual} | Impacto Atual: {imp_atual} | Nivel de Risco: {nivel_atual}", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)
    
    causa_txt = str(risco_obj.get('causa', '-')).encode('latin-1', 'replace').decode('latin-1')
    conseq_txt = str(risco_obj.get('consequencia', '-')).encode('latin-1', 'replace').decode('latin-1')
    
    pdf.set_x(15)
    pdf.multi_cell(0, 6, f"Causa: {causa_txt}", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)
    
    pdf.set_x(15)
    pdf.multi_cell(0, 6, f"Consequencia: {conseq_txt}", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)

    pdf.set_font("Helvetica", "B", 11)
    pdf.set_text_color(0, 33, 71)
    pdf.cell(0, 8, "Plano de Acoes de Mitigacao", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(1)

    if not df_ac_mon.empty:
        pdf.set_font("Helvetica", "B", 9)
        pdf.set_fill_color(0, 33, 71)
        pdf.set_text_color(255, 255, 255)
        
        pdf.cell(10, 7, "N", border=1, fill=True)
        pdf.cell(85, 7, "Acao", border=1, fill=True)
        pdf.cell(40, 7, "Responsavel", border=1, fill=True)
        pdf.cell(25, 7, "Status", border=1, fill=True)
        pdf.cell(20, 7, "Conclusao", border=1, fill=True, new_x="LMARGIN", new_y="NEXT")

        pdf.set_font("Helvetica", "", 8)
        pdf.set_text_color(0, 0, 0)
        for _, row in df_ac_mon.iterrows():
            seq = str(row.get("numero_sequencial", ""))
            acao = str(row.get("acao", "")).encode('latin-1', 'replace').decode('latin-1')[:50]
            resp = str(row.get("nome_responsavel_implementacao", "")).encode('latin-1', 'replace').decode('latin-1')[:22]
            st_ac = str(row.get("status_acao", ""))
            dt_conc = formatar_data_br(row.get("previsao_data_conclusao"))

            pdf.cell(10, 6, seq, border=1)
            pdf.cell(85, 6, acao, border=1)
            pdf.cell(40, 6, resp, border=1)
            pdf.cell(25, 6, st_ac, border=1)
            pdf.cell(20, 6, dt_conc, border=1, new_x="LMARGIN", new_y="NEXT")
    else:
        pdf.set_font("Helvetica", "I", 10)
        pdf.set_text_color(100, 100, 100)
        pdf.cell(0, 6, "Nenhuma acao de mitigacao cadastrada.", new_x="LMARGIN", new_y="NEXT")

    return bytes(pdf.output())

# ---------------------------------------------------------
# FUNÇÕES AUXILIARES DE FORMATAÇÃO E REGRAS
# ---------------------------------------------------------
def formatar_data_br(data_str):
    if not data_str:
        return "-"
    try:
        dt = datetime.strptime(data_str[:10], "%Y-%m-%d")
        return dt.strftime("%d/%m/%Y")
    except Exception:
        return data_str

def formatar_data_hora_br(data_hora_str):
    if not data_hora_str:
        return "-"
    try:
        dt = datetime.fromisoformat(data_hora_str.replace("Z", "+00:00"))
        fuso_br = timezone(timedelta(hours=-3))
        dt_br = dt.astimezone(fuso_br)
        return dt_br.strftime("%d/%m/%Y %H:%M")
    except Exception:
        try:
            dt = datetime.strptime(data_hora_str[:16].replace("T", " "), "%Y-%m-%d %H:%M")
            return dt.strftime("%d/%m/%Y %H:%M")
        except Exception:
            return data_hora_str

def obter_badge_prazo(data_conclusao_str, status_acao):
    if status_acao == "Concluída":
        return "🟢 Concluída", "success"
    if not data_conclusao_str:
        return "⚪ Sem Prazo", "off"
    
    try:
        dt_fim = datetime.strptime(data_conclusao_str[:10], "%Y-%m-%d").date()
        hoje = date.today()
        dias_restantes = (dt_fim - hoje).days

        if dias_restantes < 0:
            return f"🔴 Atrasada ({abs(dias_restantes)} dias)", "error"
        elif dias_restantes <= 7:
            return f"🟡 Próxima do Vencimento ({dias_restantes} dias)", "warning"
        else:
            return f"🟢 No Prazo ({dias_restantes} dias)", "info"
    except Exception:
        return "⚪ Data Inválida", "off"

def gerar_barra_progresso_ascii(pct):
    pct_val = max(0, min(100, int(pct or 0)))
    blocos = pct_val // 10
    vazios = 10 - blocos
    return f"{'█' * blocos}{'░' * vazios} {pct_val}%"

def calcular_nova_data_revisao(periodicidade, data_base=None):
    """Calcula a data da próxima revisão somando o ciclo à data_base (padrão: hoje)."""
    if not periodicidade:
        return None
    if data_base is None:
        data_base = date.today()
    elif isinstance(data_base, str):
        data_base = datetime.strptime(data_base[:10], "%Y-%m-%d").date()

    meses_map = {
        "Mensal": 1,
        "Trimestral": 3,
        "Semestral": 6,
        "Anual": 12
    }
    meses_add = meses_map.get(periodicidade)
    if not meses_add:
        return None

    ano = data_base.year + (data_base.month + meses_add - 1) // 12
    mes = (data_base.month + meses_add - 1) % 12 + 1
    
    # Ajusta o dia caso o mês destino tenha menos dias (ex: 31 de jan -> 28/29 de fev)
    import calendar
    ultimo_dia_mes = calendar.monthrange(ano, mes)[1]
    dia = min(data_base.day, ultimo_dia_mes)
    
    return date(ano, mes, dia).strftime("%Y-%m-%d")
    
# ---------------------------------------------------------
# RECALCULADOR DE STATUS AUTOMÁTICO (REGRA DE TRANSIÇÃO)
# ---------------------------------------------------------
def recalcular_e_atualizar_status_risco(risco_id):
    try:
        res_r_atual = supabase.table("riscos").select("situacao_status, periodicidade_revisao, proxima_revisao").eq("id", risco_id).execute()
        if not res_r_atual.data:
            return
            
        dados_r = res_r_atual.data[0]
        st_atual_banco = dados_r.get("situacao_status")
        periodicidade_r = dados_r.get("periodicidade_revisao")
        prox_rev_atual = dados_r.get("proxima_revisao")

        if st_atual_banco in ["Encerrado", "Cancelado"]:
            return

        res_acoes = supabase.table("acoes_tratamento").select("status_acao").eq("risco_id", risco_id).execute()
        acoes = res_acoes.data or []
        
        if not acoes:
            return
        
        total_acoes = len(acoes)
        concluidas = sum(1 for a in acoes if a.get("status_acao") == "Concluída")
        em_andamento = sum(1 for a in acoes if a.get("status_acao") in ["Em andamento", "Em Andamento"])

        novo_status_risco = None

        if concluidas == total_acoes:
            novo_status_risco = "Monitorado"
        elif em_andamento > 0 or concluidas > 0:
            novo_status_risco = "Em tratamento"

        if novo_status_risco:
            payload_upd = {"situacao_status": novo_status_risco}
            
            # Gatilho: Se acabou de entrar em "Monitorado" e ainda não tem data agendada, calcula a próxima revisão
            if novo_status_risco == "Monitorado" and (st_atual_banco != "Monitorado" or not prox_rev_atual):
                nova_rev_auto = calcular_nova_data_revisao(periodicidade_r)
                payload_upd["proxima_revisao"] = nova_rev_auto
                if nova_rev_auto:
                    aviso_auto = verificar_prazo_curto_ao_salvar("Risco", f"alerta_revisao_risco_{risco_id}", nova_rev_auto, f"Risco #{risco_id}")
                    if aviso_auto:
                        st.session_state["alerta_prazo_curto"] = aviso_auto
            # Se voltou para "Em tratamento" (ex: nova ação adicionada), suspende o ciclo de revisão até concluir
            elif novo_status_risco == "Em tratamento":
                payload_upd["proxima_revisao"] = None

            supabase.table("riscos").update(payload_upd).eq("id", risco_id).execute()
    except Exception as e:
        st.error(f"Erro ao recalcular status do risco: {e}")

LABELS_PROBABILIDADE_MATRIZ = {
    5: "Muito Alto<br>5",
    4: "Alto<br>4",
    3: "Médio<br>3",
    2: "Baixo<br>2",
    1: "Muito Baixo<br>1"
}

LABELS_IMPACTO_MATRIZ = {
    1: "Muito Baixo<br>1",
    2: "Baixo<br>2",
    3: "Médio<br>3",
    4: "Alto<br>4",
    5: "Muito Alto<br>5"
}

# ---------------------------------------------------------
# RENDERIZADOR DA MATRIZ DE RISCO 5X5 INDIVIDUAL
# ---------------------------------------------------------
def renderizar_matriz_risco_5x5(prob_alvo, imp_alvo, risco_id):
    matriz_cores = [
        ["cell-green", "cell-green", "cell-yellow", "cell-orange", "cell-orange"],
        ["cell-green", "cell-yellow", "cell-yellow", "cell-orange", "cell-red"],
        ["cell-yellow", "cell-yellow", "cell-orange", "cell-red", "cell-red"],
        ["cell-orange", "cell-orange", "cell-red", "cell-red", "cell-red"],
        ["cell-red", "cell-red", "cell-red", "cell-red", "cell-red"]
    ]

    cabecalho_impacto = "".join(
        f'<th style="width: 15.6%;">{LABELS_IMPACTO_MATRIZ[i]}</th>'
        for i in range(1, 6)
    )

    html_code = f"""
    <table class="risk-matrix-table">
        <thead>
            <tr>
                <th style="width: 22%;">Probabilidade \\ Impacto</th>
                {cabecalho_impacto}
            </tr>
        </thead>
        <tbody>
    """

    for prob_idx in range(5, 0, -1):
        rotulo_p = LABELS_PROBABILIDADE_MATRIZ[prob_idx]
        html_code += f'<tr><th class="row-header">{rotulo_p}</th>'
        for imp_idx in range(1, 6):
            cor_classe = matriz_cores[prob_idx - 1][imp_idx - 1]
            eh_selecionado = (prob_idx == prob_alvo and imp_idx == imp_alvo)
            
            sel_class = " cell-selected" if eh_selecionado else ""
            conteudo_celula = f"<span class='risk-pin'>🎯 #{risco_id}</span>" if eh_selecionado else f"{prob_idx * imp_idx}"

            html_code += f'<td class="{cor_classe}{sel_class}">{conteudo_celula}</td>'
        html_code += "</tr>"

    html_code += """
        </tbody>
    </table>
    """
    st.markdown(html_code, unsafe_allow_html=True)

# ---------------------------------------------------------
# RENDERIZADOR DA MATRIZ DE RISCO 5X5 CONSOLIDADA (DASHBOARD)
# ---------------------------------------------------------
def renderizar_matriz_risco_5x5_consolidada(df_riscos_filtrados):
    matriz_cores = [
        ["cell-green", "cell-green", "cell-yellow", "cell-orange", "cell-orange"],
        ["cell-green", "cell-yellow", "cell-yellow", "cell-orange", "cell-red"],
        ["cell-yellow", "cell-yellow", "cell-orange", "cell-red", "cell-red"],
        ["cell-orange", "cell-orange", "cell-red", "cell-red", "cell-red"],
        ["cell-red", "cell-red", "cell-red", "cell-red", "cell-red"]
    ]

    contagem_celulas = {}
    if not df_riscos_filtrados.empty:
        for _, r in df_riscos_filtrados.iterrows():
            p = int(r.get("probabilidade") or 1)
            i = int(r.get("impacto") or 1)
            p = max(1, min(5, p))
            i = max(1, min(5, i))
            contagem_celulas[(p, i)] = contagem_celulas.get((p, i), 0) + 1

    cabecalho_impacto = "".join(
        f'<th style="width: 15.6%;">{LABELS_IMPACTO_MATRIZ[i]}</th>'
        for i in range(1, 6)
    )

    html_code = f"""
    <table class="risk-matrix-table">
        <thead>
            <tr>
                <th style="width: 22%;">Probabilidade \\ Impacto</th>
                {cabecalho_impacto}
            </tr>
        </thead>
        <tbody>
    """

    for prob_idx in range(5, 0, -1):
        rotulo_p = LABELS_PROBABILIDADE_MATRIZ[prob_idx]
        html_code += f'<tr><th class="row-header">{rotulo_p}</th>'
        for imp_idx in range(1, 6):
            cor_classe = matriz_cores[prob_idx - 1][imp_idx - 1]
            qtd = contagem_celulas.get((prob_idx, imp_idx), 0)
            
            if qtd > 0:
                conteudo = f"<span class='risk-pin'>📊 {qtd}</span>"
                sel_class = " cell-selected"
            else:
                conteudo = "-"
                sel_class = ""

            html_code += f'<td class="{cor_classe}{sel_class}">{conteudo}</td>'
        html_code += "</tr>"

    html_code += """
        </tbody>
    </table>
    """
    st.markdown(html_code, unsafe_allow_html=True)

# ---------------------------------------------------------
# COMPONENTE VISUAL DE TIMELINE / LINHA DO TEMPO 360° UNIFICADA
# ---------------------------------------------------------
def renderizar_timeline_risco(risco_id):
    st.markdown("### 🕒 Linha do Tempo e Rastreabilidade 360°")
    
    eventos = []

    try:
        res_r = supabase.table("riscos").select("data_identificacao, gestor_risco, unidade, evento, justificativa_encerramento, usuario_encerramento, data_encerramento").eq("id", risco_id).execute()
        if res_r.data:
            r_data = res_r.data[0]
            dt_ident = r_data.get("data_identificacao")
            eventos.append({
                "tipo": "criacao",
                "data": f"{dt_ident}T00:00:00" if dt_ident else None,
                "titulo": f"🛡️ Criação / Registro do Risco #{risco_id}",
                "sub": f"Unidade: {r_data.get('unidade')} | Gestor: {r_data.get('gestor_risco')}",
                "corpo": f"Risco registrado no sistema: {r_data.get('evento')}"
            })

            if r_data.get("data_encerramento"):
                eventos.append({
                    "tipo": "encerramento",
                    "data": r_data.get("data_encerramento"),
                    "titulo": f"🔒 Encerramento Formal do Risco #{risco_id}",
                    "sub": f"Responsável: {r_data.get('usuario_encerramento') or 'Não informado'}",
                    "corpo": f"**Justificativa:** {r_data.get('justificativa_encerramento') or 'Sem justificativa registrada.'}"
                })
    except Exception:
        pass

    try:
        res_eval = supabase.table("avaliacoes_risco").select("*").eq("risco_id", risco_id).execute()
        for ev in (res_eval.data or []):
            dt_ev = ev.get("created_at") or ev.get("data_avaliacao")
            eventos.append({
                "tipo": "reavaliacao",
                "data": dt_ev,
                "titulo": f"🎯 Reavaliação de Risco (Nível {ev.get('nivel_risco')})",
                "sub": f"Probabilidade: {ev.get('probabilidade')} | Impacto: {ev.get('impacto')} | Avaliador: {ev.get('usuario_avaliador') or 'Sistema'}",
                "corpo": f"**Tipo:** {ev.get('tipo_avaliacao', 'Periódica')} | **Justificativa:** {ev.get('justificativa') or ev.get('observacao') or 'Sem observações'}"
            })
    except Exception:
        pass

    try:
        res_tram = supabase.table("tramitacoes").select("*").eq("risco_id", risco_id).execute()
        for t in (res_tram.data or []):
            eventos.append({
                "tipo": "tramitacao",
                "data": t.get("data_tramitacao"),
                "titulo": f"💬 Tramitação: {t.get('unidade_origem')} ➔ {t.get('unidade_destino')}",
                "sub": f"Remetente: {t.get('usuario_remetente')}",
                "corpo": t.get("parecer_observacao") or "Sem parecer cadastrado."
            })
    except Exception:
        pass

    try:
        res_mov = supabase.table("movimentacoes_acoes").select("*").eq("risco_id", risco_id).execute()
        for m in (res_mov.data or []):
            st_ant = m.get('status_anterior') or 'Início'
            pct = m.get('percentual_conclusao') if m.get('percentual_conclusao') is not None else 0
            eventos.append({
                "tipo": "movimentacao",
                "data": m.get("data_movimentacao"),
                "titulo": f"⚡ Ação nº {m.get('numero_sequencial')} | Avanço ({pct}%)",
                "sub": f"Status: {st_ant} ➔ {m.get('status_novo')} | Responsável: {m.get('usuario_responsavel')}",
                "corpo": m.get("descricao_avanco") or "Avanço registrado."
            })
    except Exception:
        pass

    for e in eventos:
        if not e["data"]:
            e["data"] = "1970-01-01T00:00:00"

    eventos.sort(key=lambda x: x["data"], reverse=True)

    if not eventos:
        st.info("Nenhum registro de movimentação ou histórico para este risco.")
        return

    icones_map = {
        "criacao": "📌",
        "reavaliacao": "🎯",
        "tramitacao": "💬",
        "movimentacao": "⚡",
        "encerramento": "🔒"
    }

    for ev in eventos:
        dt_fmt = formatar_data_hora_br(ev["data"]) if ev["data"] != "1970-01-01T00:00:00" else "Data não registrada"
        
        st.markdown(f"""
            <div class="timeline-item">
                <div class="timeline-header">{ev['titulo']}</div>
                <div class="timeline-date">🗓️ {dt_fmt} | {ev['sub']}</div>
                <div class="timeline-body">{ev['corpo']}</div>
            </div>
        """, unsafe_allow_html=True)

def renderizar_timeline_acao_caixa_entrada(risco_id, numero_sequencial, dados_risco):
    tab_tl_acao, tab_ctx_risco = st.tabs([
        f"⚡ Linha do Tempo da Ação nº {numero_sequencial}",
        f"🛡️ Risco #{risco_id} e Outras Ações"
    ])

    # ---------------------------------------------------------
    # ABA 1: HISTÓRICO EXCLUSIVO DA AÇÃO SELECIONADA
    # ---------------------------------------------------------
    with tab_tl_acao:
        st.markdown(f"#### 🕒 Histórico da Ação nº {numero_sequencial} (Risco #{risco_id})")
        eventos_acao = []

        # 1. Movimentações exclusivas desta ação
        try:
            res_mov = supabase.table("movimentacoes_acoes")\
                .select("*")\
                .eq("risco_id", risco_id)\
                .eq("numero_sequencial", numero_sequencial)\
                .execute()
            for m in (res_mov.data or []):
                st_ant = m.get('status_anterior') or 'Início'
                pct = m.get('percentual_conclusao') if m.get('percentual_conclusao') is not None else 0
                eventos_acao.append({
                    "data": m.get("data_movimentacao"),
                    "titulo": f"⚡ Atualização da Ação nº {numero_sequencial} | Avanço ({pct}%)",
                    "sub": f"Unidade: {m.get('unidade_responsavel') or '-'} | Status: {st_ant} ➔ {m.get('status_novo')} | Responsável: {m.get('usuario_responsavel')}",
                    "corpo": m.get("descricao_avanco") or "Avanço registrado."
                })
        except Exception:
            pass

        # 2. Tramitações explicitamente vinculadas a esta ação (e marcos formais do risco)
        try:
            res_tram = supabase.table("tramitacoes")\
                .select("*")\
                .eq("risco_id", risco_id)\
                .execute()
            
            import re
            for t in (res_tram.data or []):
                obs = t.get("parecer_observacao") or ""
                mencoes_acoes = re.findall(r"Ação\s*nº\s*(\d+)", obs, flags=re.IGNORECASE)
                eh_marco_geral = (
                    obs.startswith("Registro inicial")
                    or obs.startswith("🔒 ENCERRAMENTO FORMAL")
                )

                # Só exibe se citar esta ação específica OU for marco geral de criação/encerramento do risco
                if str(numero_sequencial) in mencoes_acoes:
                    titulo_tram = f"💬 Tramitação da Ação nº {numero_sequencial}: {t.get('unidade_origem')} ➔ {t.get('unidade_destino')}"
                elif eh_marco_geral:
                    titulo_tram = f"📌 Marco do Risco #{risco_id}: {t.get('unidade_origem')} ➔ {t.get('unidade_destino')}"
                else:
                    continue

                eventos_acao.append({
                    "data": t.get("data_tramitacao"),
                    "titulo": titulo_tram,
                    "sub": f"Remetente: {t.get('usuario_remetente')}",
                    "corpo": obs or "Sem parecer cadastrado."
                })
        except Exception:
            pass

        for e in eventos_acao:
            if not e["data"]:
                e["data"] = "1970-01-01T00:00:00"

        eventos_acao.sort(key=lambda x: x["data"], reverse=True)

        if not eventos_acao:
            st.info(f"Nenhuma movimentação registrada especificamente para a Ação nº {numero_sequencial}.")
        else:
            for ev in eventos_acao:
                dt_fmt = formatar_data_hora_br(ev["data"]) if ev["data"] != "1970-01-01T00:00:00" else "Data não registrada"
                st.markdown(f"""
                    <div class="timeline-item">
                        <div class="timeline-header">{ev['titulo']}</div>
                        <div class="timeline-date">🗓️ {dt_fmt} | {ev['sub']}</div>
                        <div class="timeline-body">{ev['corpo']}</div>
                    </div>
                """, unsafe_allow_html=True)

    # ---------------------------------------------------------
    # ABA 2: VISÃO PARALELA DO RISCO E DEMAIS AÇÕES VINCULADAS
    # ---------------------------------------------------------
    with tab_ctx_risco:
        p_r = int(dados_risco.get("probabilidade") or 1)
        i_r = int(dados_risco.get("impacto") or 1)
        n_r = int(dados_risco.get("nivel_risco") or (p_r * i_r))
        cor_r = "🔴 Crítico" if n_r >= 15 else "🟡 Médio" if n_r >= 8 else "🟢 Baixo"

        st.markdown(f"#### 🛡️ Resumo do Risco #{risco_id}")
        st.info(
            f"**Evento:** {dados_risco.get('evento', '-')}\n\n"
            f"**Unidade Gestora:** `{dados_risco.get('unidade', '-')}` | "
            f"**Gestor:** `{dados_risco.get('gestor_risco', '-')}` | "
            f"**Nível:** `{n_r}` ({cor_r}) | "
            f"**Situação:** `{dados_risco.get('situacao_status', '-')}`"
        )

        st.markdown("#### 📋 Outras Ações do Mesmo Risco (Andamento Paralelo)")
        try:
            res_outras = supabase.table("acoes_tratamento")\
                .select("numero_sequencial, acao, unidade_responsavel, nome_responsavel_implementacao, status_acao, percentual_execucao, previsao_data_conclusao")\
                .eq("risco_id", risco_id)\
                .neq("numero_sequencial", numero_sequencial)\
                .order("numero_sequencial")\
                .execute()
            outras_acoes = res_outras.data or []

            if not outras_acoes:
                st.caption("Este risco possui apenas esta ação cadastrada.")
            else:
                for oa in outras_acoes:
                    pct_oa = int(oa.get("percentual_execucao") or 0)
                    st_oa = oa.get("status_acao") or "Pendente"
                    prazo_oa = formatar_data_br(oa.get("previsao_data_conclusao"))
                    with st.container(border=True):
                        st.markdown(f"**Ação nº {oa['numero_sequencial']}:** {oa.get('acao', '-')}")
                        st.caption(
                            f"🏢 **Unidade:** `{oa.get('unidade_responsavel', '-')}` | "
                            f"👤 **Responsável:** {oa.get('nome_responsavel_implementacao', '-')} | "
                            f"📌 **Status:** `{st_oa}` ({pct_oa}%) | "
                            f"📅 **Prazo:** {prazo_oa}"
                        )
        except Exception as e:
            st.error(f"Erro ao carregar ações paralelas do risco: {e}")

# ---------------------------------------------------------
# BARRA LATERAL (USER INFO & MENU EXPANSÍVEL DINÂMICO)
# ---------------------------------------------------------
if url_logo_siger:
    st.sidebar.image(url_logo_siger, use_container_width=True)
elif os.path.exists("logo.png"):
    st.sidebar.image("logo.png", use_container_width=True)
else:
    st.sidebar.title("SIGER")
    st.sidebar.markdown("**Sistema de Gestão de Riscos**")

st.sidebar.divider()

st.sidebar.markdown(f"👤 **{usr_atual['nome']}**")
st.sidebar.caption(f"Perfil: `{perfil_usr}` | Unidade: `{usr_atual['unidade'] or 'Todas'}`")

# Botão Popover para alterar a própria senha quando logado
pop_minha_senha = st.sidebar.popover("🔑 Alterar Minha Senha", use_container_width=True)
with pop_minha_senha:
    st.markdown("### 🔑 Alterar Minha Senha")
    st.caption(f"Usuário: `{usr_atual['email']}`")
    
    with st.form("form_alterar_propria_senha"):
        senha_atual_usr = st.text_input("Senha Atual*", type="password")
        nova_senha_usr = st.text_input("Nova Senha*", type="password")
        confirma_nova_usr = st.text_input("Confirme a Nova Senha*", type="password")
        
        if st.form_submit_button("💾 Atualizar Senha", use_container_width=True):
            if not senha_atual_usr or not nova_senha_usr or not confirma_nova_usr:
                st.warning("Preencha todos os campos do formulário.")
            elif nova_senha_usr != confirma_nova_usr:
                st.error("A nova senha e a confirmação não conferem.")
            elif len(nova_senha_usr) < 6:
                st.warning("A nova senha deve ter pelo menos 6 caracteres.")
            else:
                try:
                    res_m_pw = supabase.table("usuarios").select("senha_hash").eq("id", usr_atual["id"]).execute()
                    if res_m_pw.data and verificar_senha(senha_atual_usr, res_m_pw.data[0]["senha_hash"]):
                        hash_novis = gerar_hash_senha(nova_senha_usr)
                        supabase.table("usuarios").update({"senha_hash": hash_novis}).eq("id", usr_atual["id"]).execute()
                        st.success("✅ Sua senha foi atualizada com sucesso!")
                    else:
                        st.error("Senha atual incorreta.")
                except Exception as e:
                    st.error(f"Erro ao atualizar senha: {e}")

st.sidebar.divider()

if "pagina_atual" not in st.session_state:
    st.session_state.pagina_atual = "Início"
if "sub_pagina_atual" not in st.session_state:
    st.session_state.sub_pagina_atual = None

def navegar_para(pagina, sub_pagina=None):
    pagina_ant = st.session_state.get("pagina_atual")
    sub_ant = st.session_state.get("sub_pagina_atual")

    # Só grava o log se o usuário realmente mudou de funcionalidade
    if pagina != pagina_ant or sub_pagina != sub_ant:
        destino = f"{pagina} > {sub_pagina}" if sub_pagina else pagina
        registrar_log_auditoria(
            acao="ACESSO_FUNCIONALIDADE",
            detalhes=f"Acessou a funcionalidade: {destino}"
        )

    st.session_state.pagina_atual = pagina
    st.session_state.sub_pagina_atual = sub_pagina

st.sidebar.subheader("Menu Principal")

# 1. Início e Caixa de Entrada
st.sidebar.markdown('<div class="btn-inicio-sidebar">', unsafe_allow_html=True)
if st.sidebar.button("🏠 Início", use_container_width=True, key="btn_inicio_top"):
    navegar_para("Início")

if is_admin or pode("gr_acoes", "acesso") or pode("cx_entrada", "ver"):
    if st.sidebar.button("📥 Caixa de Entrada", use_container_width=True, key="btn_cx_entrada_top"):
        navegar_para("Caixa de Entrada")
st.sidebar.markdown('</div>', unsafe_allow_html=True)

st.sidebar.divider()

# 2. Expander Administração
items_adm = [
    ("👥 Usuários", "Usuários", "adm_usuarios"),
    ("🔐 Perfis e Permissões", "Perfis e Permissões", "adm_perfis"),
    ("📜 Controle de Acessos", "Controle de Acessos", "adm_auditoria"),
    ("🖼️ Identidade Visual", "Identidade Visual", "adm_id_visual"),
    ("✍ Texto da Tela Inicial", "Texto da Tela Inicial", "adm_texto_home"),
    ("🔧 Configurações Gerais", "Configurações Gerais", "adm_config_gerais")
]

items_adm_visiveis = [item for item in items_adm if pode(item[2], "acesso")]

if items_adm_visiveis:
    with st.sidebar.expander("⚙ Administração", expanded=False):
        for label, sub_p, key_perm in items_adm_visiveis:
            if st.button(label, key=f"btn_{key_perm}", use_container_width=True):
                navegar_para("Administração do Sistema", sub_p)

# 3. Expander Cadastros
items_cad = [
    ("🏢 Unidades", "Unidades", "cad_unidades"),
    ("🎯 Objetivos Estratégicos", "Objetivos Estratégicos", "cad_objetivos"),
    ("🏷️ Categorias de Risco", "Categorias de Risco", "cad_categorias"),
    ("📚 Documentos da Biblioteca", "Documentos da Biblioteca", "cad_doc_biblioteca")
]
items_cad_visiveis = [item for item in items_cad if pode(item[2], "acesso")]

if items_cad_visiveis:
    with st.sidebar.expander("📝 Cadastros", expanded=False):
        for label, sub_p, key_perm in items_cad_visiveis:
            if st.button(label, key=f"btn_{key_perm}", use_container_width=True):
                navegar_para("Cadastros", sub_p)

# 4. Expander Gestão de Riscos
items_gr = [
    ("📋 Riscos", "Riscos", "gr_riscos"),
    ("📋 Ações de Tratamento", "Ações de Tratamento", "gr_acoes"),
    ("🎯 Reavaliação do Nível de Risco", "Reavaliação do Nível de Risco", "gr_reavaliacao")
]
items_gr_visiveis = [item for item in items_gr if pode(item[2], "acesso")]

if items_gr_visiveis:
    with st.sidebar.expander("🛡️ Gestão de Riscos", expanded=False):
        for label, sub_p, key_perm in items_gr_visiveis:
            if st.button(label, key=f"btn_{key_perm}", use_container_width=True):
                navegar_para("Gestão de Riscos", sub_p)

# 5. Expander Dashboards
items_dash = [
    ("📌 Acompanhamento Individual de Riscos", "Acompanhamento Individual de Riscos", "dash_acomp"),
    ("📈 Painel Geral de Riscos", "Painel Geral de Riscos", "dash_geral")
]
items_dash_visiveis = [item for item in items_dash if pode(item[2], "acesso")]

if items_dash_visiveis:
    with st.sidebar.expander("📊 Dashboards", expanded=False):
        for label, sub_p, key_perm in items_dash_visiveis:
            if st.button(label, key=f"btn_{key_perm}", use_container_width=True):
                navegar_para("Dashboards", sub_p)

# 6. Expander Integrações e Indicadores (KRI)
if is_admin or pode("adm_config_gerais", "acesso") or is_gestor:
    with st.sidebar.expander("🔌 Integrações", expanded=False):
        if st.button("🔗 Central de Conexões (KRI)", key="btn_integ_menu", use_container_width=True):
            navegar_para("Integrações Institucionais")

# 7. Expander Biblioteca
if is_admin or pode("bib_normativas", "leitura"):
    with st.sidebar.expander("📚 Biblioteca", expanded=False):
        if st.button("📄 Documentos e Normativas", key="btn_bib_doc", use_container_width=True):
            navegar_para("Biblioteca", "Documentos e Normativas")

st.sidebar.divider()

if st.sidebar.button("🚪 Sair / Logout", use_container_width=True, key="btn_logout_bottom"):
    registrar_log_auditoria(
        acao="LOGOUT",
        detalhes="Usuário encerrou a sessão (Logout) no SIGER."
    )
    st.session_state.usuario_logado = None
    st.session_state.pagina_atual = "Início"
    st.session_state.sub_pagina_atual = None
    st.rerun()

# ---------------------------------------------------------
# PÁGINA: INÍCIO
# ---------------------------------------------------------
if st.session_state.pagina_atual == "Início":
    if url_logo_instituicao:
        col_t1, col_t2 = st.columns([3, 1])
        with col_t1:
            st.title("SIGER - Sistema de Gestão de Riscos")
        with col_t2:
            st.image(url_logo_instituicao, width=180)
    else:
        st.title("SIGER - Sistema de Gestão de Riscos")
    
    if perfil_usr == "Banca":
        st.success("🎓 **Bem-vindo(a), membro da Banca Examinadora!** Seu perfil foi habilitado para a navegação e avaliação técnica dos módulos de gestão de riscos do SIGER.")

    texto_inicio_personalizado = ""
    try:
        res_cfg = supabase.table("configuracoes").select("valor").eq("chave", "texto_pagina_inicial").execute()
        if res_cfg.data and len(res_cfg.data) > 0:
            texto_inicio_personalizado = res_cfg.data[0]["valor"]
    except Exception:
        texto_inicio_personalizado = ""

    if texto_inicio_personalizado:
        st.markdown(f'<div class="texto-justificado">{texto_inicio_personalizado}</div>', unsafe_allow_html=True)
    else:
        st.markdown("""
        <div class="texto-justificado">
        Bem-vindo ao <b>SIGER</b>, a solução integrada para mapeamento, avaliação e monitoramento de riscos 
        institucionais no âmbito das Instituições Federais de Ensino Superior (IFES).
        </div>
        """, unsafe_allow_html=True)
        
    st.divider()
    st.info("👈 Utilize o menu lateral para navegar entre os módulos do sistema.")

# ---------------------------------------------------------
# PÁGINA: INTEGRAÇÕES INSTITUCIONAIS & INDICADORES (KRI)
# ---------------------------------------------------------
elif st.session_state.pagina_atual == "Integrações Institucionais":
    st.title("🔗 Central de Conexões (KRI)")
    st.caption("Interoperabilidade entre o SIGER e sistemas governamentais e institucionais para alimentação de indicadores dinâmicos de risco.")

    tab_vis, tab_test = st.tabs(["🏛️ Sistemas e Conectores Institucionais", "🧪 Integração em Tempo Real (UFSM)"])

    with tab_vis:
        try:
            res_int = supabase.table("integracoes_sistemas").select("*").order("id").execute()
            sistemas = res_int.data or []
            
            if sistemas:
                st.write(f"Total de conectores cadastrados na arquitetura do SIGER: **{len(sistemas)}**")
                for s in sistemas:
                    st_cor = "🟢" if s.get("status_integracao") == "Ativa" else "🟡"
                    with st.expander(f"{st_cor} **{s['nome_sistema']}** ({s.get('orgao_ug', 'UFSM')}) - Status: `{s.get('status_integracao')}`"):
                        st.write(f"**Finalidade:** {s.get('finalidade')}")
                        st.write(f"**Tipo de Conexão:** `{s.get('tipo_conexao')}`")
                        
                        # Tratamento e sanitização visual dos Dados Compartilhados
                        dados_brutos = str(s.get("dados_compartilhados", "") or "")
                        dados_clean = (
                            dados_brutos.replace("**", "")
                            .replace("R ", "R$ ")
                            .replace("R$R$", "R$")
                        )

                        if "|" in dados_clean:
                            partes = dados_clean.split("|")
                            l_princ = s.get("label_principal") or "Contratos / Registros"
                            l_sec = s.get("label_secundario") or "Valor Total"
                            l_kri = s.get("label_kri") or "Indicador / Ticket Médio"

                            val_p = partes[0].strip() if len(partes) > 0 else "-"
                            val_s = partes[1].strip() if len(partes) > 1 else "-"
                            val_k = partes[2].strip() if len(partes) > 2 else "-"

                            fmt_dados = f"{l_princ}: **{val_p}** &nbsp;|&nbsp; {l_sec}: **{val_s}** &nbsp;|&nbsp; {l_kri}: **{val_k}**"
                        else:
                            fmt_dados = dados_clean if dados_clean else "Nenhum dado sincronizado."

                        st.markdown(f"**Dados Compartilhados:** {fmt_dados}")
                        st.caption(f"Última Sincronização: {formatar_data_hora_br(s.get('ultima_sincronizacao'))}")
            else:
                st.info("Nenhuma integração cadastrada no banco de dados.")
        except Exception as e:
            st.error(f"Erro ao carregar mapa de integrações: {e}")

    with tab_test:
        st.subheader("🌐 Teste de Conexão Webservice - PNCP / Compras.gov (UFSM)")
        st.write("Sincronização com a base de dados do Portal Nacional de Contratações Públicas para extração do volume de contratos vigentes da **UFSM (UG 153164 / CNPJ 95.591.764/0001-05)**.")
        
        # 1. Consulta dados salvos previamente no banco
        dados_salvos = None
        try:
            res_int = supabase.table("integracoes_sistemas").select("*").ilike("nome_sistema", "%Compras.gov%").execute()
            if res_int.data:
                dados_salvos = res_int.data[0]
        except Exception as e:
            st.warning(f"Erro ao consultar cache local: {e}")

        string_kri = dados_salvos.get("dados_compartilhados", "128|R$ 15.400.000,00|R$ 120.312,50") if dados_salvos else "128|R$ 15.400.000,00|R$ 120.312,50"
        ultima_sinc = formatar_data_hora_br(dados_salvos.get("ultima_sincronizacao")) if dados_salvos else "Nunca"

        # Trata a string gravada, sanitizando caso haja resquícios do formato antigo
        if "|" in string_kri:
            partes = string_kri.split("|")
            qtd_vigentes = partes[0].strip()
            val_total = partes[1].strip()
            ticket_medio = partes[2].strip()
        else:
            # Fallback para extrair apenas os números se houver formato legado
            import re
            nums = re.findall(r'\d+', string_kri)
            qtd_vigentes = nums[0] if nums else "128"
            val_total = "R$ 15.400.000,00"
            ticket_medio = "R$ 120.312,50"

        # Exibição em 4 colunas com números limpos
        col_m1, col_m2, col_m3, col_m4 = st.columns(4)
        with col_m1:
            st.metric("Contratos Vigentes", f"{qtd_vigentes}")
        with col_m2:
            st.metric("Valor Total Vigente", f"{val_total}")
        with col_m3:
            st.metric("Ticket Médio", f"{ticket_medio}")
        with col_m4:
            st.metric("Última Sincronização", ultima_sinc)

        st.divider()

        # Botão de sincronização em segundo plano
        estado_pncp = obter_estado_sync_pncp()

        if st.button("🔄 Sincronizar Contratos Vigentes da UFSM", type="primary", disabled=estado_pncp["rodando"]):
            if not dados_salvos or not dados_salvos.get("id"):
                st.error(
                    "A integração Compras.gov.br / PNCP "
                    "não foi localizada na tabela integracoes_sistemas."
                )
            else:
                t = threading.Thread(
                    target=executar_sync_pncp_background,
                    args=(
                        dados_salvos["id"],
                        usr_atual.get("id"),
                        usr_atual.get("nome", "Sistema"),
                        usr_atual.get("email", "sistema@siger.local"),
                        usr_atual.get("unidade")
                    ),
                    daemon=True
                )
                t.start()
                st.rerun()

        if estado_pncp["rodando"]:
            st.info(f"⏳ Sincronizando em segundo plano: **{estado_pncp['progresso']}**. Você pode navegar para outras telas enquanto o processo finaliza.")

# ---------------------------------------------------------
# PÁGINA: ADMINISTRAÇÃO DO SISTEMA
# ---------------------------------------------------------
elif st.session_state.pagina_atual == "Administração do Sistema" and (is_admin or any(pode(k, "acesso") for k in ["adm_usuarios", "adm_perfis", "adm_auditoria", "adm_id_visual", "adm_texto_home", "adm_config_gerais", "integ_kri"])):
    sub = st.session_state.sub_pagina_atual or "Usuários"
    
    # 1. SUBPÁGINA: USUÁRIOS
    if sub == "Usuários" and pode("adm_usuarios", "acesso"):
        st.title("👥 Usuários")
        st.caption("Gerenciamento e cadastro de usuários do sistema.")
        
        tab_users_list, tab_user_new = st.tabs(["🔍 Usuários Cadastrados", "➕ Cadastrar Novo Usuário"])
        
        with tab_users_list:
            try:
                res_u = supabase.table("vw_usuarios_detalhados").select("*").order("nome").execute()
                lista_u = res_u.data or []
                
                if lista_u:
                    st.write(f"Total de usuários cadastrados: **{len(lista_u)}**")
                    for u_item in lista_u:
                        st_ativo = "🟢 Ativo" if u_item.get("ativo") else "🔴 Inativo"
                        with st.expander(f"👤 {u_item['nome']} ({u_item['email']}) - Perfil: {u_item.get('perfil_nome')} | {st_ativo}"):
                            st.write(f"**Unidade:** {u_item.get('unidade_sigla') or 'Todas'}")
                            st.write(f"**Data de Criação:** {formatar_data_hora_br(u_item.get('created_at') or u_item.get('criado_em'))}")
                            
                            if pode("adm_usuarios", "alterar"):
                                pop_edit_u = st.popover("✏️ Editar Usuário")
                                with pop_edit_u:
                                    with st.form(f"form_edit_user_{u_item['id']}"):
                                        e_nome = st.text_input("Nome", value=u_item["nome"])
                                        e_ativo = st.checkbox("Ativo", value=u_item.get("ativo", True))
                                        
                                        res_p = supabase.table("perfis").select("*").execute().data or []
                                        mapa_perfis = {p["nome"]: p["id"] for p in res_p}
                                        idx_p = list(mapa_perfis.keys()).index(u_item.get("perfil_nome")) if u_item.get("perfil_nome") in mapa_perfis else 0
                                        e_perfil = st.selectbox("Perfil de Acesso", list(mapa_perfis.keys()), index=idx_p)
                                        
                                        res_un = supabase.table("unidades").select("sigla").execute().data or []
                                        opts_un = ["Nenhuma / Todas"] + [un["sigla"] for un in res_un]
                                        idx_u_sig = opts_un.index(u_item.get("unidade_sigla")) if u_item.get("unidade_sigla") in opts_un else 0
                                        e_unid = st.selectbox("Unidade Responsável", opts_un, index=idx_u_sig)
                                        
                                        nueva_pass = st.text_input("Nova Senha (deixe em branco se não desejar alterar)", type="password")
                                        
                                        if st.form_submit_button("💾 Salvar"):
                                            dados_upd = {
                                                "nome": e_nome,
                                                "ativo": e_ativo,
                                                "perfil_id": mapa_perfis[e_perfil],
                                                "unidade_sigla": None if e_unid == "Nenhuma / Todas" else e_unid
                                            }
                                            if nueva_pass.strip():
                                                dados_upd["senha_hash"] = gerar_hash_senha(nueva_pass.strip())
                                                
                                            supabase.table("usuarios").update(dados_upd).eq("id", u_item["id"]).execute()
                                            
                                            # AUDITORIA: Registro de edição de usuário
                                            registrar_log_auditoria(
                                                acao="ALTERACAO_USUARIO",
                                                detalhes=f"Usuário ID {u_item['id']} ({u_item['email']}) atualizado. Nome: {e_nome}, Perfil: {e_perfil}, Unidade: {e_unid}, Ativo: {e_ativo}"
                                            )
                                            
                                            st.success("Usuário atualizado com sucesso!")
                                            st.rerun()
                else:
                    st.info("Nenhum usuário cadastrado.")
            except Exception as e:
                st.error(f"Erro ao carregar usuários: {e}")
                
        with tab_user_new:
            if not pode("adm_usuarios", "incluir"):
                st.warning("Seu perfil não possui permissão para cadastrar novos usuários.")
            else:
                with st.form("form_novo_usuario", clear_on_submit=True):
                    col_u1, col_u2 = st.columns(2)
                    with col_u1:
                        new_nome = st.text_input("Nome Completo*")
                        new_email = st.text_input("E-mail Institucional*")
                        new_senha = st.text_input("Senha Inicial*", type="password")
                    with col_u2:
                        res_p = supabase.table("perfis").select("*").execute().data or []
                        mapa_perfis = {p["nome"]: p["id"] for p in res_p}
                        new_perfil = st.selectbox("Perfil de Acesso*", list(mapa_perfis.keys()))
                        
                        res_un = supabase.table("unidades").select("sigla").execute().data or []
                        opts_un = ["Nenhuma / Todas"] + [un["sigla"] for un in res_un]
                        new_unid = st.selectbox("Unidade Responsável", opts_un)
                        
                    if st.form_submit_button("💾 Cadastrar Usuário"):
                        if not new_nome or not new_email or not new_senha:
                            st.warning("Preencha todos os campos obrigatórios.")
                        else:
                            try:
                                hash_pw = gerar_hash_senha(new_senha)
                                res_ins = supabase.table("usuarios").insert({
                                    "nome": new_nome,
                                    "email": new_email.strip().lower(),
                                    "senha_hash": hash_pw,
                                    "perfil_id": mapa_perfis[new_perfil],
                                    "unidade_sigla": None if new_unid == "Nenhuma / Todas" else new_unid,
                                    "ativo": True
                                }).execute()
                                
                                # AUDITORIA: Registro de inclusão de novo usuário
                                registrar_log_auditoria(
                                    acao="INCLUSAO_USUARIO",
                                    detalhes=f"Novo usuário cadastrado: {new_nome} ({new_email.strip().lower()}), Perfil: {new_perfil}, Unidade: {new_unid}"
                                )
                                
                                st.success("✅ Usuário criado com sucesso!")
                                st.rerun()
                            except Exception as e:
                                st.error(f"Erro ao cadastrar usuário: {e}")

    # 2. SUBPÁGINA: PERFIS E PERMISSÕES DE ACESSO
    elif sub == "Perfis e Permissões" and pode("adm_perfis", "acesso"):
        st.title("🔐 Gerenciamento de Perfis e Permissões")
        st.caption("Configure individualmente o nível de acesso e operação para cada um dos módulos do SIGER.")

        try:
            res_perfis = supabase.table("perfis").select("*").order("id").execute()
            lista_perfis = res_perfis.data or []
        except Exception as e:
            st.error(f"Erro ao carregar perfis: {e}")
            lista_perfis = []

        if lista_perfis:
            mapa_p = {p["nome"]: p for p in lista_perfis}
            
            perfil_sel_nome = st.selectbox(
                "🎯 Selecione o Perfil para Configurar Permissões:", 
                list(mapa_p.keys()),
                key="sb_selecao_perfil_matriz"
            )
            
            perfil_obj = mapa_p[perfil_sel_nome]
            p_id = perfil_obj["id"]
            eh_perfil_admin = (perfil_sel_nome == "Admin")

            try:
                res_p_fresca = supabase.table("perfis").select("permissoes_json").eq("id", p_id).execute()
                m_perms = res_p_fresca.data[0].get("permissoes_json") if res_p_fresca.data else {}
            except Exception:
                m_perms = perfil_obj.get("permissoes_json") or {}

            if not isinstance(m_perms, dict):
                m_perms = {}

            def def_perm(modulo, operacao, val_default=True):
                if eh_perfil_admin and modulo in ["adm_usuarios", "adm_perfis"]:
                    return True
                mod_dict = m_perms.get(modulo)
                if isinstance(mod_dict, dict) and operacao in mod_dict:
                    return bool(mod_dict[operacao])
                return val_default

            st.divider()

            sfx = f"p{p_id}"

            keys_defaults = {
                f"chk_usr_acc_{sfx}": def_perm("adm_usuarios", "acesso"),
                f"chk_usr_inc_{sfx}": def_perm("adm_usuarios", "incluir"),
                f"chk_usr_alt_{sfx}": def_perm("adm_usuarios", "alterar"),
                f"chk_usr_exc_{sfx}": def_perm("adm_usuarios", "excluir"),
                f"chk_prf_acc_{sfx}": def_perm("adm_perfis", "acesso"),
                f"chk_prf_inc_{sfx}": def_perm("adm_perfis", "incluir"),
                f"chk_prf_alt_{sfx}": def_perm("adm_perfis", "alterar"),
                f"chk_prf_exc_{sfx}": def_perm("adm_perfis", "excluir"),
                f"chk_aud_acc_{sfx}": def_perm("adm_auditoria", "acesso"),
                f"chk_aud_alt_{sfx}": def_perm("adm_auditoria", "alterar"),
                f"chk_idv_acc_{sfx}": def_perm("adm_id_visual", "acesso"),
                f"chk_idv_alt_{sfx}": def_perm("adm_id_visual", "alterar"),
                f"chk_txt_acc_{sfx}": def_perm("adm_texto_home", "acesso"),
                f"chk_txt_alt_{sfx}": def_perm("adm_texto_home", "alterar"),
                f"chk_cfg_acc_{sfx}": def_perm("adm_config_gerais", "acesso"),
                f"chk_cfg_alt_{sfx}": def_perm("adm_config_gerais", "alterar"),
                f"chk_und_acc_{sfx}": def_perm("cad_unidades", "acesso"),
                f"chk_und_inc_{sfx}": def_perm("cad_unidades", "incluir"),
                f"chk_und_alt_{sfx}": def_perm("cad_unidades", "alterar"),
                f"chk_und_exc_{sfx}": def_perm("cad_unidades", "excluir"),
                f"chk_oe_acc_{sfx}": def_perm("cad_objetivos", "acesso"),
                f"chk_oe_inc_{sfx}": def_perm("cad_objetivos", "incluir"),
                f"chk_oe_alt_{sfx}": def_perm("cad_objetivos", "alterar"),
                f"chk_oe_exc_{sfx}": def_perm("cad_objetivos", "excluir"),
                f"chk_cat_acc_{sfx}": def_perm("cad_categorias", "acesso"),
                f"chk_cat_inc_{sfx}": def_perm("cad_categorias", "incluir"),
                f"chk_cat_alt_{sfx}": def_perm("cad_categorias", "alterar"),
                f"chk_cat_exc_{sfx}": def_perm("cad_categorias", "excluir"),
                f"chk_doc_acc_{sfx}": def_perm("cad_doc_biblioteca", "acesso"),
                f"chk_doc_inc_{sfx}": def_perm("cad_doc_biblioteca", "incluir"),
                f"chk_doc_exc_{sfx}": def_perm("cad_doc_biblioteca", "excluir"),
                f"chk_rsk_acc_{sfx}": def_perm("gr_riscos", "acesso"),
                f"chk_rsk_inc_{sfx}": def_perm("gr_riscos", "incluir"),
                f"chk_rsk_alt_{sfx}": def_perm("gr_riscos", "alterar"),
                f"chk_rsk_exc_{sfx}": def_perm("gr_riscos", "excluir"),
                f"chk_act_acc_{sfx}": def_perm("gr_acoes", "acesso"),
                f"chk_act_inc_{sfx}": def_perm("gr_acoes", "incluir"),
                f"chk_act_alt_{sfx}": def_perm("gr_acoes", "alterar"),
                f"chk_act_exc_{sfx}": def_perm("gr_acoes", "excluir"),
                f"chk_rev_acc_{sfx}": def_perm("gr_reavaliacao", "acesso"),
                f"chk_rev_alt_{sfx}": def_perm("gr_reavaliacao", "alterar"),
                f"chk_d1_acc_{sfx}": def_perm("dash_acomp", "acesso"),
                f"chk_d1_out_{sfx}": def_perm("dash_acomp", "ver_outras_unidades"),
                f"chk_d2_acc_{sfx}": def_perm("dash_geral", "acesso"),
                f"chk_d2_out_{sfx}": def_perm("dash_geral", "ver_outras_unidades"),
                f"chk_kri_acc_{sfx}": def_perm("integ_kri", "acesso"),
                f"chk_kri_sync_{sfx}": def_perm("integ_kri", "sincronizar"),
                f"chk_bib_rd_{sfx}": def_perm("bib_normativas", "leitura"),
            }

            for k_item, val_item in keys_defaults.items():
                if k_item not in st.session_state:
                    st.session_state[k_item] = val_item

            with st.form(key=f"form_matriz_perm_{sfx}"):
                st.markdown("### ⚙️ 1. Módulo Administração")
                c1, c2, c3, c4, c5, c6 = st.columns(6)
                
                with c1:
                    st.markdown("**👥 Usuários**")
                    p_usr_acc = st.checkbox("Acessar Usuários", key=f"chk_usr_acc_{sfx}", disabled=eh_perfil_admin)
                    p_usr_inc = st.checkbox("Incluir Usuários", key=f"chk_usr_inc_{sfx}", disabled=eh_perfil_admin)
                    p_usr_alt = st.checkbox("Alterar Usuários", key=f"chk_usr_alt_{sfx}", disabled=eh_perfil_admin)
                    p_usr_exc = st.checkbox("Excluir Usuários", key=f"chk_usr_exc_{sfx}", disabled=eh_perfil_admin)
                
                with c2:
                    st.markdown("**🔐 Perfis**")
                    p_prf_acc = st.checkbox("Acessar Perfis", key=f"chk_prf_acc_{sfx}", disabled=eh_perfil_admin)
                    p_prf_inc = st.checkbox("Incluir Perfis", key=f"chk_prf_inc_{sfx}", disabled=eh_perfil_admin)
                    p_prf_alt = st.checkbox("Alterar Perfis", key=f"chk_prf_alt_{sfx}", disabled=eh_perfil_admin)
                    p_prf_exc = st.checkbox("Excluir Perfis", key=f"chk_prf_exc_{sfx}", disabled=eh_perfil_admin)

                with c3:
                    st.markdown("**📜 Controle de Acessos**")
                    p_aud_acc = st.checkbox("Acessar Controle de Acessos", key=f"chk_aud_acc_{sfx}")
                    p_aud_alt = st.checkbox("Exportar/Gerenciar", key=f"chk_aud_alt_{sfx}")

                with c4:
                    st.markdown("**🖼️ Identidade Visual**")
                    p_idv_acc = st.checkbox("Acessar Id. Visual", key=f"chk_idv_acc_{sfx}")
                    p_idv_alt = st.checkbox("Alterar Id. Visual", key=f"chk_idv_alt_{sfx}")

                with c5:
                    st.markdown("**✍ Texto Inicial**")
                    p_txt_acc = st.checkbox("Acessar Texto Inicial", key=f"chk_txt_acc_{sfx}")
                    p_txt_alt = st.checkbox("Alterar Texto Inicial", key=f"chk_txt_alt_{sfx}")

                with c6:
                    st.markdown("**🔧 Config. Gerais**")
                    p_cfg_acc = st.checkbox("Acessar Config. Gerais", key=f"chk_cfg_acc_{sfx}")
                    p_cfg_alt = st.checkbox("Alterar Config. Gerais", key=f"chk_cfg_alt_{sfx}")

                st.divider()

                st.markdown("### 📝 2. Módulo Cadastros")
                c_c1, c_c2, c_c3, c_c4 = st.columns(4)
                
                with c_c1:
                    st.markdown("**🏢 Unidades**")
                    p_und_acc = st.checkbox("Acessar Unidades", key=f"chk_und_acc_{sfx}")
                    p_und_inc = st.checkbox("Incluir Unidades", key=f"chk_und_inc_{sfx}")
                    p_und_alt = st.checkbox("Alterar Unidades", key=f"chk_und_alt_{sfx}")
                    p_und_exc = st.checkbox("Excluir Unidades", key=f"chk_und_exc_{sfx}")

                with c_c2:
                    st.markdown("**🎯 Obj. Estratégicos**")
                    p_oe_acc = st.checkbox("Acessar Obj. Estratégicos", key=f"chk_oe_acc_{sfx}")
                    p_oe_inc = st.checkbox("Incluir Obj. Estratégicos", key=f"chk_oe_inc_{sfx}")
                    p_oe_alt = st.checkbox("Alterar Obj. Estratégicos", key=f"chk_oe_alt_{sfx}")
                    p_oe_exc = st.checkbox("Excluir Obj. Estratégicos", key=f"chk_oe_exc_{sfx}")

                with c_c3:
                    st.markdown("**🏷️ Categorias**")
                    p_cat_acc = st.checkbox("Acessar Categorias", key=f"chk_cat_acc_{sfx}")
                    p_cat_inc = st.checkbox("Incluir Categorias", key=f"chk_cat_inc_{sfx}")
                    p_cat_alt = st.checkbox("Alterar Categorias", key=f"chk_cat_alt_{sfx}")
                    p_cat_exc = st.checkbox("Excluir Categorias", key=f"chk_cat_exc_{sfx}")

                with c_c4:
                    st.markdown("**📚 Doc. Biblioteca**")
                    p_doc_acc = st.checkbox("Acessar Doc. Biblioteca", key=f"chk_doc_acc_{sfx}")
                    p_doc_inc = st.checkbox("Incluir PDF Biblioteca", key=f"chk_doc_inc_{sfx}")
                    p_doc_exc = st.checkbox("Excluir PDF Biblioteca", key=f"chk_doc_exc_{sfx}")

                st.divider()

                st.markdown("### 🛡️ 3. Módulo Gestão de Riscos")
                c_g1, c_g2, c_g3 = st.columns(3)
                
                with c_g1:
                    st.markdown("**📋 Riscos**")
                    p_rsk_acc = st.checkbox("Acessar Riscos", key=f"chk_rsk_acc_{sfx}")
                    p_rsk_inc = st.checkbox("Incluir Riscos", key=f"chk_rsk_inc_{sfx}")
                    p_rsk_alt = st.checkbox("Alterar Riscos", key=f"chk_rsk_alt_{sfx}")
                    p_rsk_exc = st.checkbox("Excluir Riscos", key=f"chk_rsk_exc_{sfx}")

                with c_g2:
                    st.markdown("**📋 Ações de Tratamento**")
                    p_act_acc = st.checkbox("Acessar Ações", key=f"chk_act_acc_{sfx}")
                    p_act_inc = st.checkbox("Incluir Ações", key=f"chk_act_inc_{sfx}")
                    p_act_alt = st.checkbox("Alterar Ações", key=f"chk_act_alt_{sfx}")
                    p_act_exc = st.checkbox("Excluir Ações", key=f"chk_act_exc_{sfx}")

                with c_g3:
                    st.markdown("**🎯 Reavaliação de Risco**")
                    p_rev_acc = st.checkbox("Acessar Reavaliação", key=f"chk_rev_acc_{sfx}")
                    p_rev_alt = st.checkbox("Permitir Reavaliar Risco", key=f"chk_rev_alt_{sfx}")

                st.divider()

                st.markdown("### 📊 4. Módulo Dashboards, 🔌 5. Integrações & 📚 6. Biblioteca")
                c_d1, c_d2, c_d3, c_d4 = st.columns(4)

                with c_d1:
                    st.markdown("**📌 Acompanhamento**")
                    p_d1_acc = st.checkbox("Acessar Dash Acompanhamento", key=f"chk_d1_acc_{sfx}")
                    p_d1_outras = st.toggle("Ver Outras Unidades (Acomp)", key=f"chk_d1_out_{sfx}")

                with c_d2:
                    st.markdown("**📈 Painel Geral de Riscos**")
                    p_d2_acc = st.checkbox("Acessar Painel Geral de Riscos", key=f"chk_d2_acc_{sfx}")
                    p_d2_outras = st.toggle("Ver Outras Unidades (Geral)", key=f"chk_d2_out_{sfx}")

                with c_d3:
                    st.markdown("**🔌 Integrações e Indicadores (KRI)**")
                    p_kri_acc = st.checkbox("Acessar Central KRI", key=f"chk_kri_acc_{sfx}")
                    p_kri_sync = st.checkbox("Executar Sincronização", key=f"chk_kri_sync_{sfx}")

                with c_d4:
                    st.markdown("**📄 Doc. e Normativas**")
                    p_bib_read = st.toggle("Permitir Leitura/Download Normativas", key=f"chk_bib_rd_{sfx}")

                st.write("")
                if pode("adm_perfis", "alterar"):
                    btn_salvar_matriz = st.form_submit_button("💾 Salvar Matriz de Permissões do Perfil", use_container_width=True)

                    if btn_salvar_matriz:
                        usr_acc_val = True if eh_perfil_admin else p_usr_acc
                        usr_inc_val = True if eh_perfil_admin else p_usr_inc
                        usr_alt_val = True if eh_perfil_admin else p_usr_alt
                        usr_exc_val = True if eh_perfil_admin else p_usr_exc

                        prf_acc_val = True if eh_perfil_admin else p_prf_acc
                        prf_inc_val = True if eh_perfil_admin else p_prf_inc
                        prf_alt_val = True if eh_perfil_admin else p_prf_alt
                        prf_exc_val = True if eh_perfil_admin else p_prf_exc

                        nova_matriz = {
                            "adm_usuarios": {"acesso": usr_acc_val, "incluir": usr_inc_val, "alterar": usr_alt_val, "excluir": usr_exc_val},
                            "adm_perfis": {"acesso": prf_acc_val, "incluir": prf_inc_val, "alterar": prf_alt_val, "excluir": prf_exc_val},
                            "adm_auditoria": {"acesso": p_aud_acc, "alterar": p_aud_alt},
                            "adm_id_visual": {"acesso": p_idv_acc, "alterar": p_idv_alt},
                            "adm_texto_home": {"acesso": p_txt_acc, "alterar": p_txt_alt},
                            "adm_config_gerais": {"acesso": p_cfg_acc, "alterar": p_cfg_alt},
            
                            "cad_unidades": {"acesso": p_und_acc, "incluir": p_und_inc, "alterar": p_und_alt, "excluir": p_und_exc},
                            "cad_objetivos": {"acesso": p_oe_acc, "incluir": p_oe_inc, "alterar": p_oe_alt, "excluir": p_oe_exc},
                            "cad_categorias": {"acesso": p_cat_acc, "incluir": p_cat_inc, "alterar": p_cat_alt, "excluir": p_cat_exc},
                            "cad_doc_biblioteca": {"acesso": p_doc_acc, "incluir": p_doc_inc, "excluir": p_doc_exc},
            
                            "gr_riscos": {"acesso": p_rsk_acc, "incluir": p_rsk_inc, "alterar": p_rsk_alt, "excluir": p_rsk_exc},
                            "gr_acoes": {"acesso": p_act_acc, "incluir": p_act_inc, "alterar": p_act_alt, "excluir": p_act_exc},
                            "gr_reavaliacao": {"acesso": p_rev_acc, "alterar": p_rev_alt},
            
                            "dash_acomp": {"acesso": p_d1_acc, "ver_outras_unidades": p_d1_outras},
                            "dash_geral": {"acesso": p_d2_acc, "ver_outras_unidades": p_d2_outras},
                            "integ_kri": {"acesso": p_kri_acc, "sincronizar": p_kri_sync},
                            "bib_normativas": {"leitura": p_bib_read}
                        }

                        try:
                            res_upd = supabase.table("perfis").update({"permissoes_json": nova_matriz}).eq("id", p_id).execute()
                            
                            if not res_upd.data:
                                st.error("⚠️ O Supabase não permitiu salvar. Verifique se a Policy de UPDATE está criada no painel SQL do Supabase.")
                            else:
                                for k_item in keys_defaults.keys():
                                    if k_item in st.session_state:
                                        del st.session_state[k_item]

                                if usr_atual.get("perfil_id") == p_id:
                                    st.session_state.usuario_logado["permissoes"] = nova_matriz
                                
                                # AUDITORIA: Registro de alteração de matriz de permissões
                                registrar_log_auditoria(
                                    acao="ALTERACAO_PERMISSOES",
                                    detalhes=f"Matriz de permissões atualizada para o perfil '{perfil_sel_nome}' (ID: {p_id})"
                                )

                                st.toast(f"✅ Permissões do perfil '{perfil_sel_nome}' atualizadas com sucesso!", icon="🎉")
                                st.rerun()
                        except Exception as e:
                            st.error(f"Erro no Supabase ao salvar matriz de permissões: {e}")
                else:
                    st.info("🔒 Seu perfil não possui permissão para alterar as matrizes de permissões.")

    # 3. SUBPÁGINA: IDENTIDADE VISUAL
    elif sub == "Identidade Visual" and pode("adm_id_visual", "acesso"):
        st.title("🖼️ Identidade Visual")
        st.caption("Personalize os logotipos exibidos no sistema enviando imagens diretamente para o armazenamento.")
        
        col_v1, col_v2, col_v3 = st.columns(3)
        
        def salvar_logo_storage_e_config(file_obj, key_config, file_name):
            try:
                bytes_data = file_obj.getvalue()
                bucket = supabase.storage.from_("identidade_visual")
                
                try:
                    bucket.remove([file_name])
                except Exception:
                    pass
                
                bucket.upload(file_name, bytes_data, {"content-type": file_obj.type})
                public_url = bucket.get_public_url(file_name)
                
                supabase.table("configuracoes").upsert({
                    "chave": key_config,
                    "valor": public_url
                }, on_conflict="chave").execute()
                
                # AUDITORIA: Registro de atualização de logo
                registrar_log_auditoria(
                    acao="ALTERACAO_IDENTIDADE_VISUAL",
                    detalhes=f"Logotipo atualizado para o parâmetro '{key_config}' (Arquivo: {file_name})"
                )
                
                return True, public_url
            except Exception as e:
                return False, str(e)

        with col_v1:
            st.markdown("##### 1. Logotipo Completo SIGER")
            if url_logo_siger:
                st.image(url_logo_siger, use_container_width=True)
            else:
                st.info("Logotipo completo padrão ativo.")
                
            if pode("adm_id_visual", "alterar"):
                up_siger = st.file_uploader("Enviar novo logo completo (PNG/JPG)", type=["png", "jpg", "jpeg"], key="up_siger")
                if up_siger and st.button("💾 Atualizar Logo SIGER"):
                    ok, res_url = salvar_logo_storage_e_config(up_siger, "url_logo_siger", "logo_siger.png")
                    if ok:
                        st.success("Logo completo atualizado com sucesso!")
                        st.rerun()
                    else:
                        st.error(f"Erro ao salvar imagem: {res_url}")

        with col_v2:
            st.markdown("##### 2. Logotipo Reduzido / Ícone (Favicon)")
            if url_logo_reduzido:
                st.image(url_logo_reduzido, width=100)
            else:
                st.info("Ícone reduzido padrão ativo.")
                
            if pode("adm_id_visual", "alterar"):
                up_red = st.file_uploader("Enviar novo ícone reduzido (PNG/JPG)", type=["png", "jpg", "jpeg"], key="up_red")
                if up_red and st.button("💾 Atualizar Logo Reduzido"):
                    ok, res_url = salvar_logo_storage_e_config(up_red, "url_logo_reduzido", "logo_reduzido.png")
                    if ok:
                        st.success("Logo reduzido atualizado com sucesso!")
                        st.rerun()
                    else:
                        st.error(f"Erro ao salvar imagem: {res_url}")

        with col_v3:
            st.markdown("##### 3. Logotipo da Instituição")
            if url_logo_instituicao:
                st.image(url_logo_instituicao, use_container_width=True)
            else:
                st.info("Nenhum logotipo institucional cadastrado.")
                
            if pode("adm_id_visual", "alterar"):
                up_inst = st.file_uploader("Enviar logo institucional (PNG/JPG)", type=["png", "jpg", "jpeg"], key="up_inst")
                if up_inst and st.button("💾 Atualizar Logo Institucional"):
                    ok, res_url = salvar_logo_storage_e_config(up_inst, "url_logo_instituicao", "logo_instituicao.png")
                    if ok:
                        st.success("Logo institucional atualizado com sucesso!")
                        st.rerun()
                    else:
                        st.error(f"Erro ao salvar imagem: {res_url}")

    # 4. SUBPÁGINA: TEXTO DA TELA INICIAL
    elif sub == "Texto da Tela Inicial" and pode("adm_texto_home", "acesso"):
        st.title("✍ Texto da Tela Inicial")
        st.caption("Altere a mensagem de boas-vindas apresentada na página inicial do sistema.")
        
        texto_atual = ""
        try:
            res_txt = supabase.table("configuracoes").select("valor").eq("chave", "texto_pagina_inicial").execute()
            if res_txt.data and len(res_txt.data) > 0:
                texto_atual = res_txt.data[0]["valor"]
        except Exception as e:
            st.error(f"Erro ao carregar texto atual: {e}")

        if pode("adm_texto_home", "alterar"):
            with st.form("form_edit_texto_inicial"):
                novo_texto_home = st.text_area(
                    "Texto de Boas-Vindas e Apresentação (Suporta tags HTML como <b>, <br>, <i>)*", 
                    value=texto_atual, 
                    height=250
                )
                
                if st.form_submit_button("💾 Salvar Texto da Tela Inicial"):
                    try:
                        supabase.table("configuracoes").upsert({
                            "chave": "texto_pagina_inicial",
                            "valor": novo_texto_home
                        }, on_conflict="chave").execute()
                        
                        # AUDITORIA: Registro de alteração do texto da home
                        registrar_log_auditoria(
                            acao="ALTERACAO_TEXTO_HOME",
                            detalhes="Texto de boas-vindas da tela inicial atualizado"
                        )
                        
                        st.success("✅ Texto da tela inicial atualizado com sucesso!")
                        st.rerun()
                    except Exception as e:
                        st.error(f"Erro ao salvar texto inicial: {e}")
        else:
            st.info(texto_atual)

    # 5. SUBPÁGINA: CONFIGURAÇÕES GERAIS
    elif sub in ["Configurações Gerais", "Configurações"] and pode("adm_config_gerais", "acesso"):
        st.title("🔧 Configurações Gerais")
        st.subheader("📧 Servidor de E-mail para Envio de Notificações (SMTP)")
        st.caption("Cadastre as credenciais do servidor de e-mail institucional para envio automatizado de alertas aos usuários.")

        cfg_smtp = {}
        try:
            res_cfg = supabase.table("configuracoes").select("chave, valor").like("chave", "smtp_%").execute()
            if res_cfg.data:
                cfg_smtp = {item["chave"]: item["valor"] for item in res_cfg.data}
        except Exception as e:
            st.error(f"Erro ao carregar configurações de e-mail: {e}")

        with st.form("form_config_smtp"):
            c_s1, c_s2 = st.columns(2)
            with c_s1:
                smtp_servidor = st.text_input("Servidor SMTP*", value=cfg_smtp.get("smtp_server", "smtp.gmail.com"), placeholder="smtp.instituicao.edu.br")
                smtp_porta = st.number_input("Porta SMTP*", value=int(cfg_smtp.get("smtp_port", 587)), step=1)
            with c_s2:
                smtp_email = st.text_input("E-mail Remetente*", value=cfg_smtp.get("smtp_email", ""), placeholder="siger-notificacoes@instituicao.edu.br")
                
                senha_salva_cripto = cfg_smtp.get("smtp_password", "")
                senha_descriptografada = descriptografar_texto(senha_salva_cripto)
                
                smtp_senha = st.text_input("Senha do E-mail / App Password*", value=senha_descriptografada, type="password")

            st.caption("🔒 *A senha é mantida de forma criptografada na tabela de configurações.*")
            
            if pode("adm_config_gerais", "alterar"):
                btn_salvar_smtp = st.form_submit_button("💾 Salvar Credenciais SMTP")
                if btn_salvar_smtp:
                    if not smtp_servidor or not smtp_email or not smtp_senha:
                        st.warning("Preencha todos os campos obrigatórios da configuração SMTP.")
                    else:
                        try:
                            senha_criptografada = criptografar_texto(smtp_senha)
                            configs_para_salvar = [
                                {"chave": "smtp_server", "valor": smtp_servidor.strip()},
                                {"chave": "smtp_port", "valor": str(smtp_porta)},
                                {"chave": "smtp_email", "valor": smtp_email.strip()},
                                {"chave": "smtp_password", "valor": senha_criptografada}
                            ]
                            for item in configs_para_salvar:
                                supabase.table("configuracoes").upsert(item, on_conflict="chave").execute()
                                
                            # AUDITORIA: Registro de alteração de configurações SMTP
                            registrar_log_auditoria(
                                acao="ALTERACAO_CONFIG_SMTP",
                                detalhes=f"Configurações do servidor de e-mail (SMTP) atualizadas. Servidor: {smtp_servidor.strip()}, Porta: {smtp_porta}, E-mail Remetente: {smtp_email.strip()}"
                            )
                            
                            st.success("✅ Servidor de e-mail registrado e pronto para envio de notificações!")
                            st.rerun()
                        except Exception as e:
                            st.error(f"Erro ao salvar credenciais: {e}")
            else:
                st.write("")
                st.info("🔒 Seu perfil possui permissão apenas de leitura para visualizar as configurações do servidor SMTP.")

    # 6. SUBPÁGINA: CONTROLE DE ACESSOS E LOGS
    elif sub == "Controle de Acessos" and (is_admin or pode("adm_auditoria", "acesso") or pode("adm_usuarios", "acesso")):
        st.title("📜 Controle de Acessos")
        st.caption("Rastreamento de segurança: saiba quem acessou o SIGER, quando acessou, de qual IP e quais ações realizou.")

        col_f1, col_f2, col_f3, col_f4 = st.columns([1.2, 1.2, 1.5, 2])
        with col_f1:
            dt_inicio_aud = st.date_input("Data Inicial", value=date.today().replace(day=1), format="DD/MM/YYYY", key="dt_ini_aud")
        with col_f2:
            dt_fim_aud = st.date_input("Data Final", value=date.today(), format="DD/MM/YYYY", key="dt_fim_aud")
        with col_f3:
            tipo_evento_aud = st.selectbox("Tipo de Registro", ["Todos", "Acessos a Funcionalidades", "Logins / Logouts", "Operações (CRUD / Tramitações)"])
        with col_f4:
            busca_aud = st.text_input("🔍 Buscar por Usuário, E-mail ou Detalhes", placeholder="Digite o nome, e-mail ou módulo...").strip().lower()

        st.divider()

        try:
            # Consulta base de logs na tabela de auditoria
            query_log = supabase.table("logs_auditoria").select("*").order("data_hora", desc=True)
            res_logs = query_log.execute()
            df_logs = pd.DataFrame(res_logs.data or [])

            if not df_logs.empty:
                # Tratamento e filtragem das datas
                df_logs["dt_conv"] = pd.to_datetime(df_logs["data_hora"], errors="coerce").dt.date
                df_filtrado = df_logs[
                    (df_logs["dt_conv"] >= dt_inicio_aud) & 
                    (df_logs["dt_conv"] <= dt_fim_aud)
                ].copy()

                if tipo_evento_aud == "Acessos a Funcionalidades":
                    df_filtrado = df_filtrado[df_filtrado["acao"] == "ACESSO_FUNCIONALIDADE"]
                elif tipo_evento_aud == "Logins / Logouts":
                    df_filtrado = df_filtrado[df_filtrado["acao"].isin(["LOGIN", "LOGOUT"])]
                elif tipo_evento_aud == "Operações (CRUD / Tramitações)":
                    df_filtrado = df_filtrado[~df_filtrado["acao"].isin(["ACESSO_FUNCIONALIDADE", "LOGIN", "LOGOUT"])]

                if busca_aud:
                    df_filtrado = df_filtrado[
                        df_filtrado["usuario_nome"].str.lower().str.contains(busca_aud, na=False) |
                        df_filtrado["usuario_email"].str.lower().str.contains(busca_aud, na=False) |
                        df_filtrado["acao"].str.lower().str.contains(busca_aud, na=False) |
                        df_filtrado["detalhes"].str.lower().str.contains(busca_aud, na=False)
                    ]

                # Métricas Rápidas
                total_acessos = len(df_filtrado)
                usuarios_unicos = df_filtrado["usuario_email"].nunique() if not df_filtrado.empty else 0
                ult_acesso = formatar_data_hora_br(df_filtrado.iloc[0]["data_hora"]) if not df_filtrado.empty else "-"

                m1, m2, m3 = st.columns(3)
                m1.metric("Total de Registros no Período", total_acessos)
                m2.metric("Usuários Distintos Ativos", usuarios_unicos)
                m3.metric("Último Acesso Detectado", ult_acesso)

                st.write("")

                if not df_filtrado.empty:
                    # Formata a tabela para exibição amigável
                    df_exibir = df_filtrado.copy()
                    df_exibir["Data e Hora"] = df_exibir["data_hora"].apply(formatar_data_hora_br)
                    df_exibir["Usuário"] = df_exibir["usuario_nome"] + " (" + df_exibir["usuario_email"] + ")"
                    df_exibir["Unidade"] = df_exibir["unidade_sigla"].fillna("Administração Central / Todas")
                    df_exibir["Ação / Operação"] = df_exibir["acao"]
                    df_exibir["Descrição / Detalhes"] = df_exibir["detalhes"]
                    df_exibir["IP Origem"] = df_exibir["ip_origem"].fillna("127.0.0.1")

                    cols_f = ["Data e Hora", "Usuário", "Unidade", "Ação / Operação", "Descrição / Detalhes", "IP Origem"]
                    
                    st.dataframe(df_exibir[cols_f], use_container_width=True, hide_index=True)

                    # Exportação CSV para relatórios de auditoria
                    csv_bytes = df_exibir[cols_f].to_csv(index=False).encode('utf-8-sig')
                    st.download_button(
                        label="📥 Exportar Relatório de Auditoria (CSV)",
                        data=csv_bytes,
                        file_name=f"relatorio_auditoria_siger_{dt_inicio_aud}_a_{dt_fim_aud}.csv",
                        mime="text/csv"
                    )
                else:
                    st.info("Nenhum registro de acesso encontrado com os filtros aplicados.")
            else:
                st.info("Nenhum log de auditoria registrado no banco de dados.")

        except Exception as e:
            st.warning(f"⚠️ Nota de Configuração: Erro ao carregar logs: {e}")

# ---------------------------------------------------------
# PÁGINA: CAIXA DE ENTRADA
# ---------------------------------------------------------
elif st.session_state.pagina_atual == "Caixa de Entrada":
    st.title("📥 Caixa de Entrada de Demandas")
    st.caption("Acompanhe, gerencie, responda e tramite ações sob responsabilidade de sua unidade.")

    # --- EXIBIÇÃO DE MENSAGENS PÓS-RERUN ---
    if 'msg_sucesso_tramitacao' in st.session_state:
        st.success(st.session_state['msg_sucesso_tramitacao'])
        del st.session_state['msg_sucesso_tramitacao']

    if 'msg_email_tramitacao' in st.session_state:
        sucesso_email, msg_email = st.session_state['msg_email_tramitacao']
        if sucesso_email:
            st.info(f"📧 Notificação por e-mail: {msg_email}")
        else:
            st.warning(f"⚠️ Atenção: A demanda foi tramitada, mas o e-mail não pôde ser enviado.\n\n**Motivo:** {msg_email}")
        del st.session_state['msg_email_tramitacao']
    
    try:
        res_unid_list = supabase.table("unidades").select("sigla, nome_extenso").order("sigla").execute().data or []
        opcoes_unid = [u["sigla"] for u in res_unid_list]
    except Exception:
        opcoes_unid = []

    if not opcoes_unid:
        opcoes_unid = ["S/U"]

    unidade_usuario = usr_atual.get("unidade")
    idx_unid_def = opcoes_unid.index(unidade_usuario) if unidade_usuario in opcoes_unid else 0

    col_filtro1, col_filtro2 = st.columns([2, 2])
    with col_filtro1:
        if not unidade_usuario:
            unidade_ativa = st.selectbox("🏢 Unidade Consultada:", options=opcoes_unid, index=idx_unid_def)
        else:
            unidade_ativa = unidade_usuario
            st.selectbox("🏢 Unidade Responsável:", options=[unidade_usuario], disabled=True)
            
    with col_filtro2:
        st.write("")
        st.write("")
        st.info(f"Exibindo demandas sob responsabilidade da unidade **{unidade_ativa}**")

    st.divider()

    try:
        res_cx_acoes = supabase.table("acoes_tratamento")\
            .select("*, riscos(id, evento, causa, consequencia, unidade, gestor_risco, probabilidade, impacto, nivel_risco, objetivo_estrategico, categoria_risco, situacao_status)")\
            .eq("unidade_responsavel", unidade_ativa)\
            .order("risco_id")\
            .order("numero_sequencial")\
            .execute()
        
        lista_demandas = res_cx_acoes.data or []
    except Exception as e:
        st.error(f"Erro ao carregar demandas da caixa de entrada: {e}")
        lista_demandas = []

    demandas_pendentes = [a for a in lista_demandas if a.get("status_acao") in ["Pendente", None]]
    demandas_andamento = [a for a in lista_demandas if a.get("status_acao") in ["Em andamento", "Em Andamento"]]
    demandas_devolvidas = [a for a in lista_demandas if a.get("status_acao") == "Devolvida"]
    demandas_concluidas = [a for a in lista_demandas if a.get("status_acao") == "Concluída"]

    tab_pend, tab_and, tab_dev, tab_conc = st.tabs([
        f"📥 Novas / Pendentes ({len(demandas_pendentes)})",
        f"⏳ Em Andamento ({len(demandas_andamento)})",
        f"↩️ Devolvidas ({len(demandas_devolvidas)})",
        f"✅ Concluídas ({len(demandas_concluidas)})"
    ])

    def renderizar_lista_demandas(demandas_lista, exibe_badge_nova=False):
        if not demandas_lista:
            st.info("Nenhuma demanda encontrada nesta categoria.")
            return

        for acao_item in demandas_lista:
            r_id = acao_item["risco_id"]
            seq = acao_item["numero_sequencial"]
            nome_acao = acao_item["acao"]
            carater = acao_item.get("carater_acao", "Preventivo")
            status_ac = acao_item.get("status_acao", "Pendente")
            
            dados_risco = acao_item.get("riscos") or {}
            evento_risco = dados_risco.get("evento", "Não especificado")
            gestor_risco_origem = dados_risco.get("gestor_risco", "Não informado")
            unidade_risco_origem = dados_risco.get("unidade", unidade_ativa)
            situacao_risco = dados_risco.get("situacao_status", "Identificado")
            
            ultimo_remetente_txt = "Registro Inicial"
            try:
                res_u_tram = supabase.table("tramitacoes")\
                    .select("usuario_remetente, unidade_origem, data_tramitacao")\
                    .eq("risco_id", r_id)\
                    .order("id", desc=True)\
                    .limit(1)\
                    .execute()
                if res_u_tram.data:
                    tram_d = res_u_tram.data[0]
                    ultimo_remetente_txt = f"{tram_d.get('usuario_remetente')} ({tram_d.get('unidade_origem')})"
            except Exception:
                pass

            txt_badge_prazo, _ = obter_badge_prazo(acao_item.get("previsao_data_conclusao"), status_ac)
            badge_nova_txt = "🔵 Nova | " if (exibe_badge_nova and status_ac == "Pendente") else ""
            titulo_card = f"{badge_nova_txt}Risco #{r_id} ({situacao_risco}) | Ação {seq} | {txt_badge_prazo} | {nome_acao}"

            with st.expander(titulo_card):
                c_det1, c_det2 = st.columns([2, 1])
                
                with c_det1:
                    st.markdown(f"**Evento de Risco:** {evento_risco}")
                    st.markdown(f"**Status Atual do Risco:** `{situacao_risco}`")
                    st.markdown(f"**Ação de Tratamento:** {nome_acao}")
                    st.markdown(f"**Objetivo:** {acao_item.get('objetivo_acao', '-')}")
                    st.markdown(f"**Como Executar:** {acao_item.get('como_sera_implementada', '-')}")
                    
                with c_det2:
                    st.markdown(f"**Caráter:** `{carater}`")
                    st.markdown(f"🛡️ **Gestor do Risco:** `{gestor_risco_origem}` ({unidade_risco_origem})")
                    st.markdown(f"👤 **Responsável pela Ação:** `{acao_item.get('nome_responsavel_implementacao', 'Toda a Unidade')}`")
                    st.markdown(f"📩 **Último Remetente:** `{ultimo_remetente_txt}`")
                    st.markdown(f"**Previsão Início:** {formatar_data_br(acao_item.get('previsao_data_inicio'))}")
                    st.markdown(f"**Previsão Conclusão:** {formatar_data_br(acao_item.get('previsao_data_conclusao'))}")
                    
                st.divider()
                
                pct_atual = acao_item.get("percentual_execucao") or 0
                try:
                    res_ult_mov = supabase.table("movimentacoes_acoes")\
                        .select("percentual_conclusao, descricao_avanco, data_movimentacao")\
                        .eq("risco_id", r_id)\
                        .eq("numero_sequencial", seq)\
                        .order("id", desc=True)\
                        .limit(1)\
                        .execute()
                    
                    if res_ult_mov.data:
                        mov = res_ult_mov.data[0]
                        pct_atual = mov.get("percentual_conclusao", pct_atual)
                        st.write(f"**Avanço Atual:** `{pct_atual}%`")
                        st.progress(float(pct_atual) / 100.0)
                        st.caption(f"Última atualização ({formatar_data_hora_br(mov.get('data_movimentacao'))}): {mov.get('descricao_avanco')}")
                    else:
                        st.write(f"**Avanço Atual:** `{pct_atual}%`")
                        st.progress(float(pct_atual) / 100.0)
                except Exception:
                    st.caption("Não foi possível carregar a última movimentação.")

                col_btn_wf1, col_btn_wf2, col_btn_wf3, col_btn_wf4 = st.columns([1.2, 1.2, 1, 1])

                with col_btn_wf1:
                    if pode("gr_acoes", "alterar") or pode("gr_acoes", "acesso"):
                        pop_atuar = st.popover("⚡ Responder / Atualizar Demanda")
                        with pop_atuar:
                            st.markdown(f"### Atuação na Ação nº {seq} (Risco #{r_id})")
                            st.caption(f"Unidade Atual Responsável: **{unidade_ativa}**")
                            
                            tab_op_a, tab_op_b = st.tabs(["📝 Registrar Progresso", "🚀 Tramitar / Redirecionar"])

                            with tab_op_a:
                                with st.form(f"form_progresso_interno_{r_id}_{seq}"):
                                    st.markdown("##### Atualização Interna da Ação")
                                    
                                    pct_prog = st.slider("Percentual de Execução Concluído", 0, 100, value=int(pct_atual), step=5, key=f"sld_prog_{r_id}_{seq}")
                                    
                                    opts_st_a = ["Pendente", "Em andamento", "Concluída"]
                                    idx_st_a = opts_st_a.index(status_ac) if status_ac in opts_st_a else 1
                                    st_prog = st.selectbox("Status da Ação", opts_st_a, index=idx_st_a, key=f"sb_st_a_{r_id}_{seq}")
                                    
                                    relato_prog = st.text_area(
                                        "Relato do Avanço / Providências Adotadas*", 
                                        placeholder="Descreva as ações executadas no âmbito da própria unidade...",
                                        key=f"txt_relato_a_{r_id}_{seq}"
                                    )
                                    
                                    if st.form_submit_button("💾 Salvar Progresso Interno"):
                                        if not relato_prog.strip():
                                            st.warning("Por favor, preencha o relato do avanço.")
                                        else:
                                            try:
                                                upd_a = {
                                                    "status_acao": st_prog,
                                                    "percentual_execucao": pct_prog
                                                }
                                                if st_prog == "Concluída":
                                                    upd_a["data_conclusao_efetiva"] = date.today().strftime("%Y-%m-%d")

                                                supabase.table("acoes_tratamento").update(upd_a).eq("risco_id", r_id).eq("numero_sequencial", seq).execute()

                                                mov_a = {
                                                    "risco_id": r_id,
                                                    "numero_sequencial": seq,
                                                    "status_anterior": status_ac,
                                                    "status_novo": st_prog,
                                                    "descricao_avanco": relato_prog.strip(),
                                                    "percentual_conclusao": pct_prog,
                                                    "unidade_responsavel": unidade_ativa,
                                                    "usuario_responsavel": usr_atual["nome"]
                                                }
                                                supabase.table("movimentacoes_acoes").insert(mov_a).execute()

                                                recalcular_e_atualizar_status_risco(r_id)

                                                # LOG DE AUDITORIA: ATUALIZAÇÃO INTERNA DE PROGRESSO
                                                registrar_log_auditoria(
                                                    acao="ATUALIZACAO_PROGRESSO",
                                                    detalhes=f"Progresso registrado na Ação nº {seq} do Risco #{r_id} ({pct_prog}% - {st_prog}). Relato: {relato_prog.strip()[:100]}",
                                                    unidade_sigla=unidade_ativa
                                                )

                                                st.success("✅ Progresso registrado com sucesso!")
                                                st.rerun()
                                            except Exception as e_a:
                                                st.error(f"Erro ao salvar progresso: {e_a}")

                            with tab_op_b:
                                idx_dest_def = opcoes_unid.index(unidade_risco_origem) if unidade_risco_origem in opcoes_unid else 0
                                unid_dest_b = st.selectbox(
                                    "Encaminhar / Devolver Para Unidade*", 
                                    opcoes_unid, 
                                    index=idx_dest_def, 
                                    key=f"sb_dest_b_{r_id}_{seq}"
                                )

                                try:
                                    res_u_dest = supabase.table("usuarios")\
                                        .select("nome")\
                                        .eq("unidade_sigla", unid_dest_b)\
                                        .eq("ativo", True)\
                                        .order("nome")\
                                        .execute().data or []
                                except Exception:
                                    res_u_dest = []

                                usrs_filtrados = [u["nome"] for u in res_u_dest if u.get("nome")]
                                opts_resp_b = ["Toda a Unidade"] + usrs_filtrados

                                with st.form(f"form_tramitar_externo_{r_id}_{seq}"):
                                    st.markdown("##### Parecer e Tramitação Externa")
                                    
                                    resp_dest_b = st.selectbox("Destinatário / Responsável*", options=opts_resp_b, index=0, key=f"sb_resp_b_{r_id}_{seq}")
                                    
                                    opts_st_b = ["Em andamento", "Devolvida", "Concluída"]
                                    idx_st_b = opts_st_b.index(status_ac) if status_ac in opts_st_b else 0
                                    st_tram_b = st.selectbox("Novo Status da Ação", opts_st_b, index=idx_st_b, key=f"sb_st_b_{r_id}_{seq}")
                                    
                                    pct_tram_b = st.slider("Percentual de Execução Concluído", 0, 100, value=int(pct_atual), step=5, key=f"sld_pct_b_{r_id}_{seq}")
                                    
                                    parecer_b = st.text_area(
                                        "Parecer Técnico / Despacho de Tramitação*", 
                                        placeholder="Descreva o motivo do encaminhamento ou devolução...",
                                        key=f"txt_parecer_b_{r_id}_{seq}"
                                    )
                                    
                                    if st.form_submit_button("🚀 Confirmar Tramitação"):
                                        if not parecer_b.strip():
                                            st.warning("Preencha o parecer técnico de tramitação.")
                                        else:
                                            try:
                                                remetente_txt = usr_atual["nome"]
                                                resp_final_b = resp_dest_b
                                                email_user_b = None if resp_final_b == "Toda a Unidade" else resp_final_b

                                                unidade_origem_real = acao_item.get("unidade_responsavel") or unidade_ativa

                                                upd_b = {
                                                    "status_acao": st_tram_b,
                                                    "percentual_execucao": pct_tram_b,
                                                    "unidade_responsavel": unid_dest_b,
                                                    "nome_responsavel_implementacao": resp_final_b
                                                }
                                                if st_tram_b == "Concluída":
                                                    upd_b["data_conclusao_efetiva"] = date.today().strftime("%Y-%m-%d")

                                                supabase.table("acoes_tratamento").update(upd_b).eq("risco_id", r_id).eq("numero_sequencial", seq).execute()

                                                # Grava apenas em tramitacoes (sem duplicar em movimentacoes_acoes)
                                                tram_b = {
                                                    "risco_id": r_id,
                                                    "unidade_origem": unidade_origem_real,
                                                    "unidade_destino": unid_dest_b,
                                                    "usuario_remetente": remetente_txt,
                                                    "parecer_observacao": f"[Ação nº {seq}] {parecer_b.strip()}"
                                                }
                                                supabase.table("tramitacoes").insert(tram_b).execute()

                                                recalcular_e_atualizar_status_risco(r_id)

                                                # LOG DE AUDITORIA: TRAMITAÇÃO DE DEMANDA
                                                registrar_log_auditoria(
                                                    acao="TRAMITACAO_DEMANDA",
                                                    detalhes=f"Demanda da Ação nº {seq} do Risco #{r_id} tramitada de {unidade_ativa} para {unid_dest_b} ({resp_final_b}). Status: {st_tram_b}.",
                                                    unidade_sigla=unidade_ativa
                                                )

                                                emails_dest = obter_emails_unidade_ou_usuario(unidade_sigla=unid_dest_b, nome_usuario=email_user_b)

                                                # Tenta enviar o e-mail apenas se houver destinatários
                                                sucesso_email, msg_email = False, "Nenhum e-mail de destinatário encontrado."
                                                if emails_dest:
                                                    assunto_e = f"💬 [SIGER] Tramitação de Demanda - Risco #{r_id} (Ação {seq})"
                                                    corpo_html = f"""
                                                    <h3>Tramitação de Demanda no SIGER</h3>
                                                    <p>Olá,</p>
                                                    <p>A ação nº <b>{seq}</b> do Risco <b>#{r_id}</b> foi tramitada por <b>{remetente_txt}</b> ({unidade_ativa}) para a sua unidade (<b>{unid_dest_b}</b>).</p>
                                                    <ul>
                                                        <li><b>Status:</b> {st_tram_b} ({pct_tram_b}%)</li>
                                                        <li><b>Atribuído a:</b> {resp_final_b}</li>
                                                        <li><b>Parecer:</b> {parecer_b.strip()}</li>
                                                    </ul>
                                                    <p>Acesse a Caixa de Entrada do SIGER para acompanhar a demanda.</p>
                                                    """
                                                    sucesso_email, msg_email = enviar_email_notificacao_siger(emails_dest, assunto_e, corpo_html)

                                                # Salva a mensagem no session_state para não sumir com o st.rerun()
                                                st.session_state['msg_sucesso_tramitacao'] = f"✅ Demanda tramitada com sucesso para a unidade {unid_dest_b}!"
                                                st.session_state['msg_email_tramitacao'] = (sucesso_email, msg_email)

                                                st.rerun()

                                            except Exception as e_b:
                                                st.error(f"Erro ao tramitar demanda: {e_b}")

                with col_btn_wf2:
                    pop_ver_risco = st.popover("👁️ Detalhes do Risco")
                    with pop_ver_risco:
                        st.markdown(f"### 🛡️ Contexto Completo do Risco #{r_id}")
                        st.caption("Consulta técnica do risco de origem associado a esta ação de tratamento.")
                        
                        p_r = int(dados_risco.get("probabilidade") or 1)
                        i_r = int(dados_risco.get("impacto") or 1)
                        n_r = int(dados_risco.get("nivel_risco") or (p_r * i_r))
                        cor_r = "🔴 Crítico" if n_r >= 15 else "🟡 Médio" if n_r >= 8 else "🟢 Baixo"

                        col_rv1, col_rv2 = st.columns([2, 1])
                        with col_rv1:
                            st.markdown(f"**Evento de Risco:** {evento_risco}")
                            st.markdown(f"**Causa(s):** {dados_risco.get('causa', '-')}")
                            st.markdown(f"**Consequência(s):** {dados_risco.get('consequencia', '-')}")
                            st.markdown(f"**Unidade de Origem / Gestora:** `{unidade_risco_origem}`")
                            st.markdown(f"**Gestor do Risco:** `{gestor_risco_origem}`")
                            st.markdown(f"**Objetivo Estratégico:** `{dados_risco.get('objetivo_estrategico', '-')}`")

                        with col_rv2:
                            st.info(f"""
                            📊 **Avaliação do Risco:**
                            * **Probabilidade:** {p_r} / 5
                            * **Impacto:** {i_r} / 5
                            * **Nível de Risco:** **{n_r}** ({cor_r})
                            * **Situação:** `{situacao_risco}`
                            """)

                with col_btn_wf3:
                    if situacao_risco != "Encerrado" and (pode("gr_riscos", "alterar") or is_admin):
                        pop_encerrar = st.popover("🔒 Encerrar Risco")
                        with pop_encerrar:
                            st.markdown(f"### Encerramento Formal do Risco #{r_id}")
                            st.warning("⚠️ O encerramento formal finaliza o acompanhamento deste risco.")
            
                            with st.form(f"form_encerrar_risco_{r_id}_{seq}"):
                                st.text_input("Responsável pelo Encerramento", value=usr_atual["nome"], disabled=True, key=f"txt_resp_enc_dis_{r_id}_{seq}")
                                justificativa_enc = st.text_area("Justificativa e Parecer Final*", placeholder="Descreva os motivos...", key=f"txt_just_enc_{r_id}_{seq}")
                
                                if st.form_submit_button("🏁 Confirmar Encerramento Formal"):
                                    if not justificativa_enc.strip():
                                        st.warning("Preencha a justificativa para encerrar.")
                                    else:
                                        try:
                                            fuso_br = timezone(timedelta(hours=-3))
                                            dt_agora_iso = datetime.now(fuso_br).isoformat()
                                            resp_enc_efetivo = usr_atual["nome"]

                                            supabase.table("riscos").update({
                                                "situacao_status": "Encerrado",
                                                "data_encerramento": dt_agora_iso,
                                                "usuario_encerramento": resp_enc_efetivo,
                                                "justificativa_encerramento": justificativa_enc.strip()
                                            }).eq("id", r_id).execute()
                            
                                            dados_tram_enc = {
                                                "risco_id": r_id,
                                                "unidade_origem": unidade_ativa,
                                                "unidade_destino": unidade_ativa,
                                                "usuario_remetente": resp_enc_efetivo,
                                                "parecer_observacao": f"🔒 ENCERRAMENTO FORMAL DO RISCO: {justificativa_enc.strip()}"
                                            }
                                            supabase.table("tramitacoes").insert(dados_tram_enc).execute()

                                            # LOG DE AUDITORIA: ENCERRAMENTO FORMAL DO RISCO VIA CAIXA DE ENTRADA
                                            registrar_log_auditoria(
                                                acao="ENCERRAMENTO_RISCO",
                                                detalhes=f"Risco #{r_id} encerrado formalmente via Caixa de Entrada. Motivo: {justificativa_enc.strip()[:100]}",
                                                unidade_sigla=unidade_ativa
                                            )

                                            st.success("✅ Risco encerrado formalmente com justificativa e responsável registrados!")
                                            st.rerun()
                                        except Exception as e_enc:
                                            st.error(f"Erro ao encerrar risco: {e_enc}")

                with col_btn_wf4:
                    pop_hist = st.popover("🕒 Linha do Tempo")
                    with pop_hist:
                        renderizar_timeline_acao_caixa_entrada(r_id, seq, dados_risco)

    with tab_pend:
        renderizar_lista_demandas(demandas_pendentes, exibe_badge_nova=True)
    with tab_and:
        renderizar_lista_demandas(demandas_andamento)
    with tab_dev:
        renderizar_lista_demandas(demandas_devolvidas)
    with tab_conc:
        renderizar_lista_demandas(demandas_concluidas)

# ---------------------------------------------------------
# PÁGINA: GESTÃO DE RISCOS
# ---------------------------------------------------------
elif st.session_state.pagina_atual == "Gestão de Riscos":
    sub_gr = st.session_state.sub_pagina_atual or "Riscos"

    unidade_usuario = usr_atual.get("unidade")

    DADOS_PROB = {
        1: ("Raro", "Ocorrência excepcional. Não há histórico conhecido nem indícios concretos de que o evento possa ocorrer no período avaliado."),
        2: ("Pouco provável", "Há poucos registros ou indícios de ocorrência. O histórico sugere baixa frequência no período avaliado."),
        3: ("Provável", "Há registros recorrentes ou indícios razoáveis de que o evento possa ocorrer no período avaliado."),
        4: ("Muito provável", "Há histórico frequente ou evidências consistentes de que o evento ocorrerá no período avaliado."),
        5: ("Praticamente certo", "A ocorrência é quase garantida, sendo esperada no período avaliado, com base no histórico ou nas evidências disponíveis.")
    }

    DADOS_IMP = {
        1: ("Muito baixo", "Efeito mínimo sobre o objetivo. Não altera significativamente o resultado esperado."),
        2: ("Baixo", "Compromete parcialmente o objetivo, mas a maior parte do resultado esperado permanece alcançável."),
        3: ("Médio", "Compromete de forma relevante o alcance do objetivo, exigindo medidas corretivas."),
        4: ("Alto", "Compromete a maior parte do objetivo, podendo exigir mudanças significativas nas ações ou nos recursos previstos."),
        5: ("Muito alto", "Compromete total ou quase totalmente o alcance do objetivo ou do resultado institucional esperado.")
    }

    def renderizar_popover_guia_atribuicao():
        pop_guia = st.popover("ℹ️ Guia de Atribuição de Notas")
        with pop_guia:
            st.markdown("### 📊 Escala de Probabilidade e Impacto")
            st.markdown("**Probabilidade:** *Qual é a chance de este risco ocorrer no período considerado para o objetivo institucional?*")
            st.markdown("""
            * **1 - Raro:** Ocorrência excepcional.
            * **2 - Pouco provável:** Há poucos registros ou indícios de ocorrência.
            * **3 - Provável:** Há registros recorrentes ou indícios razoáveis.
            * **4 - Muito provável:** Há histórico frequente ou evidências consistentes.
            * **5 - Praticamente certo:** A ocorrência é quase garantida no período.
            """)
            st.divider()
            st.markdown("**Impacto:** *Caso o risco se concretize, quanto ele poderá comprometer o alcance do objetivo institucional?*")
            st.markdown("""
            * **1 - Muito baixo:** Efeito mínimo sobre o objetivo.
            * **2 - Baixo:** Compromete parcialmente o objetivo.
            * **3 - Médio:** Compromete de forma relevante (exige medidas corretivas).
            * **4 - Alto:** Compromete a maior parte do objetivo.
            * **5 - Muito alto:** Compromete total ou quase totalmente o resultado esperado.
            """)
            st.divider()
            st.info("⚡ **Nível do Risco = Probabilidade x Impacto**\n* 🟢 Baixo: 1 a 7\n* 🟡 Médio: 8 a 14\n* 🔴 Crítico: 15 a 25")

    # =========================================================
    # 1. TELA: RISCOS (CADASTRO E GESTÃO DE RISCOS)
    # =========================================================
    if sub_gr == "Riscos" and pode("gr_riscos", "acesso"):
        st.title("📋 Riscos Mapeados")
        tab1, tab2 = st.tabs(["🔍 Riscos Cadastrados", "➕ Novo Risco"])
        
        # Carrega a lista de conectores KRI para vincular nos formulários
        mapa_kri = {"Nenhum (Sem indicador associado)": None}
        try:
            res_integ = supabase.table("integracoes_sistemas").select("id, nome_sistema, orgao_ug").order("id").execute()
            if res_integ.data:
                for integ in res_integ.data:
                    rotulo = f"{integ['nome_sistema']} ({integ.get('orgao_ug', 'UFSM')})"
                    mapa_kri[rotulo] = integ['id']
        except Exception:
            pass

        with tab1:
            try:
                query_r = supabase.table("riscos").select("*, integracoes_sistemas(nome_sistema, dados_compartilhados, ultima_sincronizacao)").order("id", desc=True)
                
                if unidade_usuario:
                    query_r = query_r.eq("unidade", unidade_usuario)
                    
                resposta = query_r.execute()
                dados = resposta.data
                
                if dados:
                    st.write(f"Total de riscos registrados para a unidade **{unidade_usuario or 'Todas'}**: **{len(dados)}**")
                    
                    for r_item in dados:
                        nivel = r_item.get('nivel_risco', 1)
                        cor_nivel = "🔴 (Crítico)" if nivel >= 15 else "🟡 (Médio)" if nivel >= 8 else "🟢 (Baixo)"
                        dt_ident_fmt = formatar_data_br(r_item.get('data_identificacao'))
                        st_risco = r_item.get('situacao_status', 'Identificado')

                        per_atual_r = r_item.get('periodicidade_revisao') or 'Não definida'
                        prox_rev_r = r_item.get('proxima_revisao')
                        prox_rev_txt = formatar_data_br(prox_rev_r) if prox_rev_r else ("Aguardando Monitoramento" if st_risco not in ["Encerrado", "Cancelado"] else "-")

                        with st.expander(f"🛡️ Risco #{r_item['id']} ({st_risco}) | {r_item['unidade']} | Nível {nivel} {cor_nivel}"):
                            st.markdown(f"**Risco:** {r_item.get('evento', '')}")
                            st.markdown(f"**Causa:** {r_item.get('causa', '')} | **Consequência:** {r_item.get('consequencia', '')}")
                            st.markdown(f"**Gestor:** {r_item.get('gestor_risco', '')} | **Situação Atual:** `{st_risco}`")
                            st.markdown(f"**Data de Identificação:** {dt_ident_fmt} | **Periodicidade:** `{per_atual_r}` | **Próxima Revisão:** `{prox_rev_txt}`")

                            # ---------------------------------------------------------
                            # EXIBIÇÃO FORMATADA E RESUMIDA DO KRI CONECTADO AO RISCO
                            # ---------------------------------------------------------
                            info_kri = r_item.get("integracoes_sistemas")
                            if info_kri:
                                st.divider()
                                nome_sys = info_kri.get("nome_sistema", "Sistema Externo")
                                dados_kri = str(info_kri.get("dados_compartilhados", ""))
                                dt_sinc_kri = formatar_data_hora_br(info_kri.get("ultima_sincronizacao"))
                                
                                # Sanitização de formatação (corrige 'R ' para 'R$', limpa asteriscos soltos)
                                dados_kri_clean = (
                                    dados_kri.replace("**", "")
                                    .replace("R ", "R$ ")
                                    .replace("R$R$", "R$")
                                )
                                
                                label_kri = info_kri.get("label_kri") or "Ticket Médio"

                                if "|" in dados_kri_clean:
                                    partes = dados_kri_clean.split("|")
                                    # Pega o indicador KRI principal (3ª posição se houver, senão 2ª)
                                    val_kri_exibir = partes[2].strip() if len(partes) > 2 else partes[1].strip()
                                    resumo_kri_str = f"{label_kri}: **{val_kri_exibir}**"
                                else:
                                    resumo_kri_str = dados_kri_clean

                                # Caixa resumida alinhada ao estilo compacto do Dashboard
                                st.info(f"🔌 **Indicador Chave de Risco (KRI) Conectado — {nome_sys}:** {resumo_kri_str} *(Atualizado em: {dt_sinc_kri})*")
                            
                            st.divider()
                            
                            col_r_edit, col_r_del, col_r_enc = st.columns([1, 1, 1])
                            
                            with col_r_edit:
                                if pode("gr_riscos", "alterar"):
                                    pop_edit_r = st.popover("✏️ Editar Risco")
                                    with pop_edit_r:
                                        with st.form(f"form_edit_risco_{r_item['id']}"):
                                            st.markdown("##### Editar Informações do Risco")
                                            e_evento = st.text_area("Risco", value=r_item.get('evento', ''))
                                            e_causa = st.text_area("Causa", value=r_item.get('causa', ''))
                                            e_cons = st.text_area("Consequência", value=r_item.get('consequencia', ''))
                                            
                                            # Seleção do KRI na edição
                                            id_kri_atual = r_item.get("indicador_id")
                                            keys_kri = list(mapa_kri.keys())
                                            idx_kri_def = 0
                                            for idx_k, rot_k in enumerate(keys_kri):
                                                if mapa_kri[rot_k] == id_kri_atual:
                                                    idx_kri_def = idx_k
                                                    break

                                            e_kri_sel = st.selectbox("Indicador Chave de Risco (KRI) Associado (Opcional)", options=keys_kri, index=idx_kri_def, key=f"sb_edit_kri_{r_item['id']}")

                                            st.markdown("---")
                                            col_ed_tit, col_ed_pop = st.columns([2.5, 1.5])
                                            with col_ed_tit:
                                                st.markdown("##### Avaliação de Probabilidade e Impacto")
                                            with col_ed_pop:
                                                renderizar_popover_guia_atribuicao()

                                            col_ep1, col_ep2 = st.columns(2)
                                            with col_ep1:
                                                e_prob = st.slider("Probabilidade (1 a 5)", 1, 5, value=r_item.get('probabilidade', 1), key=f"sld_ep_{r_item['id']}")
                                                rot_ep, desc_ep = DADOS_PROB[e_prob]
                                                st.caption(f"📌 **Nota {e_prob} ({rot_ep}):** *{desc_ep}*")

                                            with col_ep2:
                                                e_imp = st.slider("Impacto (1 a 5)", 1, 5, value=r_item.get('impacto', 1), key=f"sld_ei_{r_item['id']}")
                                                rot_ei, desc_ei = DADOS_IMP[e_imp]
                                                st.caption(f"💥 **Nota {e_imp} ({rot_ei}):** *{desc_ei}*")

                                            st.markdown("---")
                                            col_eg1, col_eg2, col_eg3 = st.columns(3)
                                            with col_eg1:
                                                e_resp = st.text_input("Gestor do Risco", value=r_item.get('gestor_risco', ''))
                                            
                                            with col_eg2:
                                                options_status = ['Identificado', 'Em análise', 'Em tratamento', 'Monitorado', 'Encerrado', 'Cancelado']
                                                curr_status = r_item.get('situacao_status', 'Identificado')
                                                idx_st = options_status.index(curr_status) if curr_status in options_status else 0
                                                e_sit = st.selectbox("Situação", options_status, index=idx_st)

                                            with col_eg3:
                                                opts_periodicidade = ["Mensal", "Trimestral", "Semestral", "Anual"]
                                                curr_per = r_item.get('periodicidade_revisao')
                                                idx_per = opts_periodicidade.index(curr_per) if curr_per in opts_periodicidade else 0
                                                e_periodicidade = st.selectbox("Periodicidade de Revisão", opts_periodicidade, index=idx_per)

                                            if st.form_submit_button("💾 Salvar Alterações"):
                                                # Regra de negócio para data da próxima revisão
                                                nova_prox_rev = r_item.get("proxima_revisao")
                                                if e_sit == "Monitorado":
                                                    # Recalcula se mudou de periodicidade, se acabou de entrar em Monitorado ou se não tinha data
                                                    if curr_status != "Monitorado" or e_periodicidade != curr_per or not nova_prox_rev:
                                                        nova_prox_rev = calcular_nova_data_revisao(e_periodicidade)
                                                else:
                                                    # Se não está Monitorado (ex: voltou para Em tratamento ou Encerrado), não mantém revisão agendada
                                                    nova_prox_rev = None

                                                supabase.table("riscos").update({
                                                    "evento": e_evento,
                                                    "causa": e_causa,
                                                    "consequencia": e_cons,
                                                    "probabilidade": e_prob,
                                                    "impacto": e_imp,
                                                    "nivel_risco": e_prob * e_imp,
                                                    "gestor_risco": e_resp,
                                                    "situacao_status": e_sit,
                                                    "periodicidade_revisao": e_periodicidade,
                                                    "proxima_revisao": nova_prox_rev,
                                                    "indicador_id": mapa_kri[e_kri_sel]
                                                }).eq("id", r_item['id']).execute()

                                                fuso_br = timezone(timedelta(hours=-3))
                                                dados_avaliac = {
                                                    "risco_id": r_item['id'],
                                                    "probabilidade": e_prob,
                                                    "impacto": e_imp,
                                                    "data_avaliacao": datetime.now(fuso_br).isoformat(),
                                                    "usuario_avaliador": usr_atual["nome"],
                                                    "tipo_avaliacao": "Reavaliação Periódica",
                                                    "justificativa": f"Edição do risco (Periodicidade: {e_periodicidade} | Status: {e_sit})."
                                                }

                                                supabase.table("avaliacoes_risco").insert(dados_avaliac).execute()

                                                if nova_prox_rev:
                                                    aviso_r = verificar_prazo_curto_ao_salvar("Risco", f"alerta_revisao_risco_{r_item['id']}", nova_prox_rev, f"Risco #{r_item['id']}")
                                                    if aviso_r:
                                                        st.session_state["alerta_prazo_curto"] = aviso_r

                                                # LOG DE AUDITORIA: ALTERAÇÃO DE RISCO
                                                registrar_log_auditoria(
                                                    acao="ALTERACAO_RISCO",
                                                    detalhes=f"Risco ID #{r_item['id']} alterado. Prob: {e_prob}, Imp: {e_imp}, Status: {e_sit}, Periodicidade: {e_periodicidade}.",
                                                    unidade_sigla=r_item.get("unidade")
                                                )

                                                st.success("✅ Risco atualizado com sucesso!")
                                                st.rerun()

                            with col_r_del:
                                if pode("gr_riscos", "excluir"):
                                    pop_del_r = st.popover("🗑️ Excluir Risco")
                                    with pop_del_r:
                                        st.warning("Deseja realmente excluir este risco?")
                                        if st.button("Confirmar Exclusão", key=f"btn_del_r_{r_item['id']}"):
                                            try:
                                                supabase.table("riscos").delete().eq("id", r_item['id']).execute()

                                                # LOG DE AUDITORIA: EXCLUSÃO DE RISCO
                                                registrar_log_auditoria(
                                                    acao="EXCLUSAO_RISCO",
                                                    detalhes=f"Risco ID #{r_item['id']} ({r_item.get('evento', '')[:60]}...) foi excluído permanentemente.",
                                                    unidade_sigla=r_item.get("unidade")
                                                )

                                                st.success("Risco excluído!")
                                                st.rerun()
                                            except Exception as e:
                                                st.error(f"Erro ao excluir: {e}")

                            with col_r_enc:
                                if st_risco != "Encerrado" and pode("gr_riscos", "alterar"):
                                    pop_enc_cad = st.popover("🔒 Encerrar Formalmente")
                                    with pop_enc_cad:
                                        with st.form(f"form_encerrar_cad_r_{r_item['id']}"):
                                            resp_enc_cad = st.text_input("Gestor/Responsável*", value=usr_atual["nome"])
                                            justificativa_enc_cad = st.text_area("Justificativa*", placeholder="Informe a justificativa do encerramento...")
                
                                            if st.form_submit_button("🏁 Confirmar Encerramento"):
                                                if not justificativa_enc_cad.strip() or not resp_enc_cad.strip():
                                                    st.warning("Preencha todos os campos obrigatórios.")
                                                else:
                                                    try:
                                                        fuso_br = timezone(timedelta(hours=-3))
                                                        dt_agora_iso = datetime.now(fuso_br).isoformat()
                                                        supabase.table("riscos").update({
                                                            "situacao_status": "Encerrado",
                                                            "data_encerramento": dt_agora_iso,
                                                            "usuario_encerramento": resp_enc_cad.strip(),
                                                            "justificativa_encerramento": justificativa_enc_cad.strip()
                                                        }).eq("id", r_item['id']).execute()
                            
                                                        dados_tram_enc = {
                                                            "risco_id": r_item['id'],
                                                            "unidade_origem": r_item.get('unidade', 'S/U'),
                                                            "unidade_destino": r_item.get('unidade', 'S/U'),
                                                            "usuario_remetente": resp_enc_cad.strip(),
                                                            "parecer_observacao": f"🔒 ENCERRAMENTO FORMAL DO RISCO: {justificativa_enc_cad.strip()}"
                                                        }
                                                        supabase.table("tramitacoes").insert(dados_tram_enc).execute()

                                                        # LOG DE AUDITORIA: ENCERRAMENTO DE RISCO
                                                        registrar_log_auditoria(
                                                            acao="ENCERRAMENTO_RISCO",
                                                            detalhes=f"Risco ID #{r_item['id']} encerrado formalmente. Motivo: {justificativa_enc_cad.strip()[:100]}",
                                                            unidade_sigla=r_item.get("unidade")
                                                        )

                                                        st.success("✅ Risco encerrado formalmente!")
                                                        st.rerun()
                                                    except Exception as e_enc:
                                                        st.error(f"Erro ao encerrar risco: {e_enc}")
                else:
                    st.info(f"Nenhum risco cadastrado para a unidade '{unidade_usuario}' até o momento.")
            except Exception as e:
                st.error(f"Erro ao carregar dados do banco: {e}")
                
        with tab2:
            if not pode("gr_riscos", "incluir"):
                st.warning("Seu perfil não possui permissão para cadastrar novos riscos.")
            else:
                try:
                    res_unidades = supabase.table("unidades").select("sigla, nome_extenso").order("sigla").execute().data or []
                    res_oe = supabase.table("objetivos_estrategicos").select("codigo, descricao, gestao").eq("ativo", True).order("codigo").execute().data or []
                    res_cat = supabase.table("categorias_riscos").select("id, tipo, sub_tipo, detalhamento").order("tipo").execute().data or []
                except Exception:
                    res_unidades, res_oe, res_cat = [], [], []

                mapa_unidades = {f"{u['sigla']} - {u['nome_extenso']}": u['sigla'] for u in res_unidades} if res_unidades else {"S/U": None}
                mapa_oe = {f"{o['codigo']} - {o['descricao']}" + (f" ({o['gestao']})" if o.get('gestao') else ""): o['codigo'] for o in res_oe} if res_oe else {"Nenhum": None}

                def formatar_nome_categoria(c):
                    tipo = c.get('tipo', '')
                    sub = c.get('sub_tipo', '')
                    det = c.get('detalhamento', '')
                    if det:
                        return f"{tipo} / {sub} / {det}"
                    return f"{tipo} / {sub}"

                mapa_cat = {formatar_nome_categoria(c): c['id'] for c in res_cat} if res_cat else {"Nenhuma": None}

                st.markdown("##### 1. Contexto do Risco")
                col_c1, col_c2 = st.columns(2)
                with col_c1:
                    if not unidade_usuario:
                        unid_label = st.selectbox("Unidade Responsável*", options=list(mapa_unidades.keys()), key="sb_unid_novo_r")
                        unidade_sigla_final = mapa_unidades[unid_label]
                    else:
                        st.text_input("Unidade Responsável*", value=f"{unidade_usuario}", disabled=True, key="ti_unid_novo_r")
                        unidade_sigla_final = unidade_usuario

                with col_c2:
                    oe_label = st.selectbox("Objetivo Estratégico Relacionado*", options=list(mapa_oe.keys()), key="sb_oe_novo_r")
                    cat_label = st.selectbox("Categoria do Risco*", options=list(mapa_cat.keys()), key="sb_cat_novo_r")

                st.markdown("##### 2. Identificação e Análise do Risco")
                evento_input = st.text_area("Risco*", placeholder="Descreva o evento de risco...", key="ta_evento_novo_r")
                
                col_i1, col_i2 = st.columns(2)
                with col_i1:
                    causa_input = st.text_area("Causa(s)*", placeholder="Quais fatores geram este risco?", key="ta_causa_novo_r")
                with col_i2:
                    consequencia_input = st.text_area("Consequência(s)*", placeholder="Quais os impactos?", key="ta_cons_novo_r")

                # Seleção do KRI no novo cadastro
                kri_sel_novo = st.selectbox("Indicador Chave de Risco (KRI) Associado (Opcional)", options=list(mapa_kri.keys()), key="sb_kri_novo_r")

                col_tit, col_ajuda = st.columns([3, 1])
                with col_tit:
                    st.markdown("##### 3. Avaliação")
                with col_ajuda:
                    renderizar_popover_guia_atribuicao()

                col_a1, col_a2 = st.columns(2)
                with col_a1:
                    prob_val = st.slider("Probabilidade (1 a 5)", 1, 5, 3, key="sld_prob_novo")
                    rotulo_p, desc_p = DADOS_PROB[prob_val]
                    st.caption(f"📌 **Nota {prob_val} ({rotulo_p}):** *{desc_p}*")

                with col_a2:
                    imp_val = st.slider("Impacto (1 a 5)", 1, 5, 3, key="sld_imp_novo")
                    rotulo_i, desc_i = DADOS_IMP[imp_val]
                    st.caption(f"💥 **Nota {imp_val} ({rotulo_i}):** *{desc_i}*")

                st.markdown("##### 4. Governança e Prazos")
                col_g1, col_g2, col_g3 = st.columns(3)
                with col_g1:
                    resp_input = st.text_input("Gestor do Risco*", value=usr_atual["nome"], key="ti_resp_novo_r")
                with col_g2:
                    dt_identificacao = st.date_input("Data de Identificação*", datetime.now(), format="DD/MM/YYYY", key="di_dt_novo_r")
                with col_g3:
                    periodicidade_sel = st.selectbox("Periodicidade de Revisão", ["Mensal", "Trimestral", "Semestral", "Anual"], key="sb_per_novo_r")

                submitted_risco = st.button("💾 Salvar Risco", type="primary", key="btn_salvar_novo_risco")
                
                if submitted_risco:
                    if not evento_input or not resp_input:
                        st.warning("Preencha os campos obrigatórios.")
                    else:
                        nivel_calc = prob_val * imp_val
                        novo_risco_dados = {
                            "unidade": unidade_sigla_final,
                            "objetivo_estrategico": mapa_oe[oe_label],
                            "categoria_risco": mapa_cat[cat_label],
                            "evento": evento_input,
                            "causa": causa_input,
                            "consequencia": consequencia_input,
                            "probabilidade": prob_val,
                            "impacto": imp_val,
                            "nivel_risco": nivel_calc,
                            "gestor_risco": resp_input,
                            "data_identificacao": dt_identificacao.strftime("%Y-%m-%d"),
                            "periodicidade_revisao": periodicidade_sel,
                            "proxima_revisao": None,
                            "situacao_status": "Identificado",
                            "indicador_id": mapa_kri[kri_sel_novo]
                        }
                        try:
                            res_novo_risco = supabase.table("riscos").insert(novo_risco_dados).execute()
                            
                            if res_novo_risco.data and len(res_novo_risco.data) > 0:
                                novo_risco_id = res_novo_risco.data[0]["id"]

                                # LOG DE AUDITORIA: INCLUSÃO DE RISCO
                                registrar_log_auditoria(
                                    acao="INCLUSAO_RISCO",
                                    detalhes=f"Novo risco registrado (ID #{novo_risco_id}): {evento_input[:80]}...",
                                    unidade_sigla=unidade_sigla_final
                                )

                                dados_tramitacao_inicial = {
                                    "risco_id": novo_risco_id,
                                    "unidade_origem": unidade_sigla_final,
                                    "unidade_destino": unidade_sigla_final,
                                    "usuario_remetente": resp_input,
                                    "parecer_observacao": "Registro inicial e identificação do risco no sistema."
                                }
                                supabase.table("tramitacoes").insert(dados_tramitacao_inicial).execute()

                            st.success("✅ Risco registrado com sucesso!")
                            st.rerun()
                        except Exception as e:
                            st.error(f"Erro ao salvar o risco no banco de dados: {e}")

    # =========================================================
    # 2. TELA: REAVALIAÇÃO DO NÍVEL DE RISCO (COM HISTÓRICO)
    # =========================================================
    elif sub_gr == "Reavaliação do Nível de Risco" and pode("gr_reavaliacao", "acesso"):
        st.title("🎯 Reavaliação do Nível de Risco")
        st.caption("Atualize a probabilidade e o impacto do risco e grave o histórico de reavaliações.")

        try:
            query_reav = supabase.table("riscos").select("*").order("id", desc=True)
            if unidade_usuario:
                query_reav = query_reav.eq("unidade", unidade_usuario)
                
            res_riscos = query_reav.execute()
            lista_riscos = res_riscos.data or []
        except Exception as e:
            st.error(f"Erro ao carregar lista de riscos: {e}")
            lista_riscos = []

        if not lista_riscos:
            st.info(f"Nenhum risco sob gestão da unidade '{unidade_usuario}' para reavaliação.")
        else:
            mapa_riscos_reav = {f"Risco #{r['id']} | {r['unidade']} - {r['evento'][:60]}...": r for r in lista_riscos}
            risco_sel_label = st.selectbox("🎯 Selecione o Risco para Reavaliar:", list(mapa_riscos_reav.keys()))
            risco_obj = mapa_riscos_reav[risco_sel_label]
            r_id = risco_obj["id"]

            st.divider()

            col_inf1, col_inf2 = st.columns([2, 1])
            with col_inf1:
                st.markdown(f"### 🛡️ Risco #{r_id}: {risco_obj.get('evento')}")
                st.markdown(f"**Unidade:** `{risco_obj.get('unidade')}` | **Gestor:** `{risco_obj.get('gestor_risco', '-')}`")
                st.markdown(f"**Causa:** {risco_obj.get('causa', '-')}")
                st.markdown(f"**Consequência:** {risco_obj.get('consequencia', '-')}")

            with col_inf2:
                p_at = int(risco_obj.get("probabilidade") or 1)
                i_at = int(risco_obj.get("impacto") or 1)
                n_at = int(risco_obj.get("nivel_risco") or (p_at * i_at))
                cor_n = "🔴 Crítico" if n_at >= 15 else "🟡 Médio" if n_at >= 8 else "🟢 Baixo"

                st.info(f"""
                📊 **Situação Atual do Risco:**
                * **Probabilidade:** {p_at} / 5
                * **Impacto:** {i_at} / 5
                * **Nível de Risco:** **{n_at}** ({cor_n})
                """)

            st.divider()

            col_rtit, col_rpop = st.columns([3, 1])
            with col_rtit:
                st.markdown("### 📝 Formulário de Reavaliação")
            with col_rpop:
                renderizar_popover_guia_atribuicao()

            col_sl1, col_sl2 = st.columns(2)
            with col_sl1:
                p_nova = st.slider("Nova Probabilidade (1 a 5)*", 1, 5, value=p_at, key=f"sld_pn_{r_id}")
                rot_pn, desc_pn = DADOS_PROB[p_nova]
                st.caption(f"📌 **Nota {p_nova} ({rot_pn}):** *{desc_pn}*")

            with col_sl2:
                i_novo = st.slider("Novo Impacto (1 a 5)*", 1, 5, value=i_at, key=f"sld_in_{r_id}")
                rot_in, desc_in = DADOS_IMP[i_novo]
                st.caption(f"💥 **Nota {i_novo} ({rot_in}):** *{desc_in}*")

            just_reav = st.text_area(
                "Justificativa da Reavaliação*", 
                placeholder="Descreva as razões técnicas, ações implementadas ou evidências que justificam a alteração da nota...",
                key=f"ta_just_reav_{r_id}"
            )

            novo_nivel_calc = p_nova * i_novo
            cor_novo_n = "🔴 Crítico" if novo_nivel_calc >= 15 else "🟡 Médio" if novo_nivel_calc >= 8 else "🟢 Baixo"
            st.caption(f"⚡ **Novo Nível do Risco Calculado:** `{novo_nivel_calc}` ({cor_novo_n})")

            if pode("gr_reavaliacao", "alterar"):
                btn_sub_reav = st.button("💾 Confirmar e Gravar Nova Avaliação", type="primary", key=f"btn_salvar_reav_{r_id}")

                if btn_sub_reav:
                    if not just_reav.strip():
                        st.warning("Preencha a justificativa da reavaliação.")
                    else:
                        try:
                            upd_reav_risco = {
                                "probabilidade": p_nova,
                                "impacto": i_novo,
                                "nivel_risco": novo_nivel_calc
                            }

                            # Se o risco já está Monitorado, renova o prazo da próxima revisão para o próximo ciclo
                            if risco_obj.get("situacao_status") == "Monitorado":
                                nova_dt_rev = calcular_nova_data_revisao(risco_obj.get("periodicidade_revisao"))
                                if nova_dt_rev:
                                    upd_reav_risco["proxima_revisao"] = nova_dt_rev

                            supabase.table("riscos").update(upd_reav_risco).eq("id", r_id).execute()

                            if upd_reav_risco.get("proxima_revisao"):
                                aviso_rev = verificar_prazo_curto_ao_salvar("Risco", f"alerta_revisao_risco_{r_id}", upd_reav_risco["proxima_revisao"], f"Risco #{r_id}")
                                if aviso_rev:
                                    st.session_state["alerta_prazo_curto"] = aviso_rev

                            fuso_br = timezone(timedelta(hours=-3))
                            supabase.table("avaliacoes_risco").insert({
                                "risco_id": r_id,
                                "probabilidade": p_nova,
                                "impacto": i_novo,
                                "data_avaliacao": datetime.now(fuso_br).isoformat(),
                                "usuario_avaliador": usr_atual["nome"],
                                "tipo_avaliacao": "Reavaliação Periódica",
                                "justificativa": just_reav.strip()
                            }).execute()

                            # LOG DE AUDITORIA: REAVALIAÇÃO DE RISCO
                            registrar_log_auditoria(
                                acao="REAVALIACAO_RISCO",
                                detalhes=f"Risco #{r_id} reavaliado para Nível {novo_nivel_calc} (P: {p_nova}, I: {i_novo}). Justificativa: {just_reav.strip()[:100]}",
                                unidade_sigla=risco_obj.get("unidade")
                            )

                            st.toast(f"✅ Risco #{r_id} reavaliado com sucesso para Nível {novo_nivel_calc}!", icon="🎉")
                            st.success(f"✅ Risco #{r_id} reavaliado com sucesso para Nível {novo_nivel_calc}!")
                            st.rerun()
                        except Exception as e:
                            st.error(f"Erro ao salvar reavaliação: {e}")
            else:
                st.info("🔒 Seu perfil possui permissão apenas para visualização e simulação deste módulo.")

    # =========================================================
    # 3. TELA: AÇÕES DE TRATAMENTO (FLUXO DE CRIAÇÃO E TRAMITAÇÃO)
    # =========================================================
    elif pode("gr_acoes", "acesso"):
        st.title("📋 Ações de Tratamento")

        #QUADRO DE LEGENDA DE STATUS NO CANTO SUPERIOR DIREITO
        col1, col2 = st.columns([1, 1])
        with col2:
            st.markdown("""
                <div style="background-color: #f8f9fa; border: 1px solid #ddd; border-radius: 6px; padding: 10px; font-size: 0.82rem; margin-top: 5px; margin-bottom: -15px; white-space: normal; word-wrap: break-word;">
                    <p style="margin: 0; font-weight: bold; color: #002147; padding-bottom: 5px;">📍 Dicionário do Caráter da Ação</p>
                    <p style="margin: 2px 0;">🟢 <b>Preventivo:</b> Atua antes do incidente acontecer, reduzindo a probabilidade de um risco se concretizar.</p>
                    <p style="margin: 2px 0;">🟡 <b>Corretivo:</b> Atua após a identificação de uma falha ou ocorrência, eliminando a causa raiz para evitar repetições.</p>
                    <p style="margin: 2px 0;">🔵 <b>Compensatório:</b> Atua como alternativa ou contenção quando não é possível mitigar o risco imediatamente, reduzindo os danos.</p>
                </div>
            """, unsafe_allow_html=True)

        tab_list_acoes, tab_nova_acao = st.tabs(["🔍 Ações Cadastradas", "➕ Cadastrar Nova Ação de Tratamento"])
        
        with tab_list_acoes:
            try:
                res_acoes = supabase.table("acoes_tratamento").select("*, riscos(id, evento, unidade)").order("risco_id").order("numero_sequencial").execute()
                dados_acoes = res_acoes.data or []

                if unidade_usuario:
                    dados_acoes = [
                        ac for ac in dados_acoes
                        if ac.get("unidade_responsavel") == unidade_usuario 
                        or (ac.get("riscos") and ac["riscos"].get("unidade") == unidade_usuario)
                    ]
                
                if dados_acoes:
                    st.write(f"Total de ações de tratamento visíveis para **{unidade_usuario or 'Todas'}**: **{len(dados_acoes)}**")
                    
                    for acao_item in dados_acoes:
                        r_id = acao_item["risco_id"]
                        seq = acao_item["numero_sequencial"]
                        carater = acao_item["carater_acao"]
                        nome_acao = acao_item["acao"]
                        
                        dados_risco_rel = acao_item.get("riscos") or {}
                        evento_txt = dados_risco_rel.get("evento", "Não especificado")
                        
                        badge_carater = "🟢" if carater == "Preventivo" else "🟡" if carater == "Corretivo" else "🔵"
                        
                        dt_inicio_fmt = formatar_data_br(acao_item.get('previsao_data_inicio'))
                        dt_conclusao_fmt = formatar_data_br(acao_item.get('previsao_data_conclusao'))
                        
                        with st.expander(f"{badge_carater} Risco #{r_id} | Ação {seq}: {nome_acao}"):
                            st.markdown(f"**Risco:** {evento_txt}")
                            st.markdown(f"**Caráter da Ação:** {carater}")
                            st.markdown(f"**Status da Ação:** `{acao_item.get('status_acao', 'Pendente')}`")
                            st.markdown(f"**Objetivo da Ação:** {acao_item['objetivo_acao']}")
                            st.markdown(f"**Unidade Responsável:** `{acao_item['unidade_responsavel']}`")
                            st.markdown(f"**Responsável pela Implementação:** `{acao_item['nome_responsavel_implementacao']}`")
                            st.markdown(f"**Como será Implementada:** {acao_item['como_sera_implementada']}")
                            st.markdown(f"**Período de Execução:** {dt_inicio_fmt} até {dt_conclusao_fmt}")
                            
                            col_ac_edit, col_ac_del = st.columns([1, 1])
                            
                            with col_ac_edit:
                                if pode("gr_acoes", "alterar"):
                                    pop_edit_ac = st.popover("✏️ Editar Ação")
                                    with pop_edit_ac:
                                        with st.form(f"form_edit_acao_{r_id}_{seq}"):
                                            edit_nome_ac = st.text_input("Ação", value=nome_acao)
                                            
                                            idx_carater = ["Preventivo", "Corretivo", "Compensatório"].index(carater) if carater in ["Preventivo", "Corretivo", "Compensatório"] else 0
                                            edit_carater = st.selectbox("Caráter da Ação", ["Preventivo", "Corretivo", "Compensatório"], index=idx_carater)

                                            edit_obj = st.text_area("Objetivo da Ação", value=acao_item['objetivo_acao'])

                                            res_un_ed = supabase.table("unidades").select("sigla").order("sigla").execute().data or []
                                            opts_un_ed = [u["sigla"] for u in res_un_ed] if res_un_ed else [acao_item['unidade_responsavel']]
                                            unid_ant_ac = acao_item.get('unidade_responsavel')
                                            idx_un_ed = opts_un_ed.index(unid_ant_ac) if unid_ant_ac in opts_un_ed else 0
                                            edit_unid_ac = st.selectbox("Unidade Responsável", options=opts_un_ed, index=idx_un_ed)

                                            edit_resp = st.text_input("Responsável pela Implementação", value=acao_item['nome_responsavel_implementacao'])
                                            edit_como = st.text_area("Como será Implementada", value=acao_item['como_sera_implementada'])
                                            
                                            d_i = datetime.strptime(acao_item['previsao_data_inicio'], "%Y-%m-%d").date() if acao_item.get('previsao_data_inicio') else datetime.now().date()
                                            d_f = datetime.strptime(acao_item['previsao_data_conclusao'], "%Y-%m-%d").date() if acao_item.get('previsao_data_conclusao') else datetime.now().date()
                                            
                                            edit_dt_i = st.date_input("Previsão Início", value=d_i, format="DD/MM/YYYY")
                                            edit_dt_f = st.date_input("Previsão Conclusão", value=d_f, format="DD/MM/YYYY")
                                            
                                            if st.form_submit_button("💾 Salvar Alterações"):
                                                if edit_dt_f < edit_dt_i:
                                                    st.error("A data de conclusão não pode ser anterior à data de início.")
                                                else:
                                                    supabase.table("acoes_tratamento").update({
                                                        "acao": edit_nome_ac,
                                                        "carater_acao": edit_carater,
                                                        "objetivo_acao": edit_obj,
                                                        "unidade_responsavel": edit_unid_ac,
                                                        "nome_responsavel_implementacao": edit_resp,
                                                        "como_sera_implementada": edit_como,
                                                        "previsao_data_inicio": edit_dt_i.strftime("%Y-%m-%d"),
                                                        "previsao_data_conclusao": edit_dt_f.strftime("%Y-%m-%d")
                                                    }).eq("risco_id", r_id).eq("numero_sequencial", seq).execute()

                                                    # Garante continuidade A -> B se a unidade foi trocada na edição
                                                    if unid_ant_ac and edit_unid_ac != unid_ant_ac:
                                                        supabase.table("tramitacoes").insert({
                                                            "risco_id": r_id,
                                                            "unidade_origem": unid_ant_ac,
                                                            "unidade_destino": edit_unid_ac,
                                                            "usuario_remetente": usr_atual["nome"],
                                                            "parecer_observacao": f"[Ação nº {seq}] Redirecionamento administrativo de unidade responsável (novo responsável: {edit_resp})."
                                                        }).execute()

                                                    aviso_ed_ac = verificar_prazo_curto_ao_salvar("Ação de Tratamento", f"alerta_prazo_acao_{r_id}_{seq}", edit_dt_f.strftime("%Y-%m-%d"), f"Risco #{r_id} / Ação {seq}")
                                                    if aviso_ed_ac:
                                                        st.session_state["alerta_prazo_curto"] = aviso_ed_ac
                                                    
                                                    # LOG DE AUDITORIA: ALTERAÇÃO DE AÇÃO
                                                    registrar_log_auditoria(
                                                        acao="ALTERACAO_ACAO",
                                                        detalhes=f"Ação nº {seq} do Risco #{r_id} alterada. Responsável: {edit_resp}.",
                                                        unidade_sigla=acao_item.get("unidade_responsavel")
                                                    )

                                                    st.success("Ação atualizada!")
                                                    st.rerun()

                            with col_ac_del:
                                if pode("gr_acoes", "excluir"):
                                    pop_del_ac = st.popover("🗑️ Excluir Ação")
                                    with pop_del_ac:
                                        st.warning("Deseja remover esta ação de tratamento?")
                                        if st.button("Confirmar Exclusão", key=f"btn_del_ac_{r_id}_{seq}"):
                                            try:
                                                supabase.table("acoes_tratamento").delete().eq("risco_id", r_id).eq("numero_sequencial", seq).execute()
                                                recalcular_e_atualizar_status_risco(r_id)

                                                # LOG DE AUDITORIA: EXCLUSÃO DE AÇÃO
                                                registrar_log_auditoria(
                                                    acao="EXCLUSAO_ACAO",
                                                    detalhes=f"Ação nº {seq} do Risco #{r_id} excluída.",
                                                    unidade_sigla=acao_item.get("unidade_responsavel")
                                                )

                                                st.success("Ação removida e status do risco atualizado!")
                                                st.rerun()
                                            except Exception as e:
                                                st.error(f"Erro ao excluir ação: {e}")
                else:
                    st.info(f"Nenhuma ação de tratamento cadastrada ou visível para a unidade '{unidade_usuario}' até o momento.")
            except Exception as e:
                st.error(f"Erro ao carregar ações de tratamento: {e}")
                
        with tab_nova_acao:
            if not pode("gr_acoes", "incluir"):
                st.warning("Seu perfil de usuário possui acesso apenas de leitura para cadastrar ações.")
            else:
                try:
                    query_r_db = supabase.table("riscos").select("id, evento, unidade").order("id")
                    if unidade_usuario:
                        query_r_db = query_r_db.eq("unidade", unidade_usuario)
                        
                    res_riscos_db = query_r_db.execute().data or []
                    res_unid_db = supabase.table("unidades").select("sigla, nome_extenso").order("sigla").execute().data or []
                except Exception:
                    res_riscos_db, res_unid_db = [], []
                    
                if not res_riscos_db:
                    st.warning(f"⚠️ É necessário ter pelo menos um Risco cadastrado sob gestão da unidade '{unidade_usuario}' para criar uma Ação de Tratamento.")
                else:
                    mapa_riscos = {f"Risco #{r['id']} - {r['evento'] if r['evento'] else 'Sem Risco'}" : (r['id'], r['unidade']) for r in res_riscos_db}
                    opcoes_unid_siglas = [u['sigla'] for u in res_unid_db] if res_unid_db else ["S/U"]

                    risco_selecionado_label = st.selectbox("Selecione o Risco Mapeado da Sua Unidade*", options=list(mapa_riscos.keys()))
                    id_risco_sel, unidade_origem_risco = mapa_riscos[risco_selecionado_label]
                    
                    try:
                        res_seq = supabase.table("acoes_tratamento").select("numero_sequencial").eq("risco_id", id_risco_sel).order("numero_sequencial", desc=True).limit(1).execute()
                        prox_seq = (res_seq.data[0]["numero_sequencial"] + 1) if res_seq.data else 1
                    except Exception:
                        prox_seq = 1
                        
                    st.info(f"📌 Esta será a **Ação nº {prox_seq}** associada ao **Risco #{id_risco_sel}** ({unidade_origem_risco}).")

                    idx_unid_resp_def = opcoes_unid_siglas.index(unidade_usuario) if unidade_usuario in opcoes_unid_siglas else 0
                    unidade_resp_sel = st.selectbox("Unidade Responsável pela Execução*", options=opcoes_unid_siglas, index=idx_unid_resp_def, key="sb_unid_resp_cad_acao")

                    try:
                        res_u_cad = supabase.table("usuarios")\
                            .select("nome")\
                            .eq("unidade_sigla", unidade_resp_sel)\
                            .eq("ativo", True)\
                            .order("nome")\
                            .execute().data or []
                    except Exception:
                        res_u_cad = []

                    usrs_cad_filtrados = [u["nome"] for u in res_u_cad if u.get("nome")]
                    opts_resp_cad = ["Toda a Unidade"] + usrs_cad_filtrados

                    with st.form("form_cadastrar_acao_tratamento", clear_on_submit=True):
                        col_a1, col_a2 = st.columns(2)
                        with col_a1:
                            acao_input = st.text_input("Ação de Tratamento*", placeholder="Ex: Implementar rotina diária de backup automatizado")
                            carater_sel = st.selectbox("Caráter da Ação*", options=["Preventivo", "Corretivo", "Compensatório"])
                            nome_resp_sel = st.selectbox("Nome do Responsável pela Implementação*", options=opts_resp_cad, index=0)
                        
                        with col_a2:
                            dt_inicio = st.date_input("Previsão da Data do Início*", datetime.now(), format="DD/MM/YYYY")
                            dt_conclusao = st.date_input("Previsão da Data da Conclusão*", datetime.now(), format="DD/MM/YYYY")

                        objetivo_input = st.text_area("Objetivo da Ação*", placeholder="O que se pretende alcançar com esta ação?")
                        como_input = st.text_area("Como será Implementada a Ação*", placeholder="Descreva o passo a passo...")

                        st.caption("* Campos de preenchimento obrigatório.")
                        submitted_acao = st.form_submit_button("🚀 Cadastrar Ação e Notificar Unidade Responsável")

                        if submitted_acao:
                            if not acao_input or not objetivo_input or not como_input:
                                st.warning("Por favor, preencha todos os campos obrigatórios do formulário.")
                            elif dt_conclusao < dt_inicio:
                                st.error("A Previsão da Data de Conclusão não pode ser anterior à Data do Início.")
                            else:
                                nome_resp_final = nome_resp_sel
                                email_usr_notif = None if nome_resp_final == "Toda a Unidade" else nome_resp_final

                                dados_nova_acao = {
                                    "risco_id": id_risco_sel,
                                    "numero_sequencial": prox_seq,
                                    "acao": acao_input,
                                    "carater_acao": carater_sel,
                                    "objetivo_acao": objetivo_input,
                                    "unidade_responsavel": unidade_resp_sel,
                                    "nome_responsavel_implementacao": nome_resp_final,
                                    "como_sera_implementada": como_input,
                                    "previsao_data_inicio": dt_inicio.strftime("%Y-%m-%d"),
                                    "previsao_data_conclusao": dt_conclusao.strftime("%Y-%m-%d"),
                                    "status_acao": "Pendente"
                                }
                                try:
                                    supabase.table("acoes_tratamento").insert(dados_nova_acao).execute()

                                    aviso_nv_ac = verificar_prazo_curto_ao_salvar("Ação de Tratamento", f"alerta_prazo_acao_{id_risco_sel}_{prox_seq}", dt_conclusao.strftime("%Y-%m-%d"), f"Risco #{id_risco_sel} / Ação {prox_seq}")
                                    if aviso_nv_ac:
                                        st.session_state["alerta_prazo_curto"] = aviso_nv_ac

                                    # LOG DE AUDITORIA: INCLUSÃO DE AÇÃO
                                    registrar_log_auditoria(
                                        acao="INCLUSAO_ACAO",
                                        detalhes=f"Nova Ação nº {prox_seq} vinculada ao Risco #{id_risco_sel} e atribuída à unidade {unidade_resp_sel}.",
                                        unidade_sigla=unidade_resp_sel
                                    )
                                    
                                    dados_mov_inicial = {
                                        "risco_id": id_risco_sel,
                                        "numero_sequencial": prox_seq,
                                        "status_anterior": None,
                                        "status_novo": "Pendente",
                                        "descricao_avanco": f"Ação cadastrada e atribuída à unidade {unidade_resp_sel}.",
                                        "percentual_conclusao": 0,
                                        "unidade_responsavel": unidade_resp_sel,
                                        "usuario_responsavel": nome_resp_final
                                    }
                                    supabase.table("movimentacoes_acoes").insert(dados_mov_inicial).execute()

                                    dados_tramitacao_acao = {
                                        "risco_id": id_risco_sel,
                                        "unidade_origem": unidade_origem_risco or unidade_resp_sel,
                                        "unidade_destino": unidade_resp_sel,
                                        "usuario_remetente": usr_atual["nome"],
                                        "parecer_observacao": f"[Ação nº {prox_seq}] Registrada e atribuída à unidade {unidade_resp_sel} ({nome_resp_final})."
                                    }
                                    supabase.table("tramitacoes").insert(dados_tramitacao_acao).execute()

                                    supabase.table("riscos").update({"situacao_status": "Em tratamento"}).eq("id", id_risco_sel).execute()

                                    emails_dest = obter_emails_unidade_ou_usuario(unidade_sigla=unidade_resp_sel, nome_usuario=email_usr_notif)
                                    if emails_dest:
                                        assunto_e = f"🛡️ [SIGER] Nova Ação de Tratamento Atribuída - Risco #{id_risco_sel} (Ação {prox_seq})"
                                        corpo_html = f"""
                                        <h3>Nova Ação de Tratamento Atribuída</h3>
                                        <p>Olá,</p>
                                        <p>Uma nova ação foi vinculada ao Risco <b>#{id_risco_sel}</b> ({unidade_origem_risco}) e atribuída para a sua unidade (<b>{unidade_resp_sel}</b>).</p>
                                        <ul>
                                            <li><b>Ação:</b> {acao_input}</li>
                                            <li><b>Responsável Atribuído:</b> {nome_resp_final}</li>
                                            <li><b>Prazo de Conclusão:</b> {dt_conclusao.strftime('%d/%m/%Y')}</li>
                                        </ul>
                                        <p>Acesse a Caixa de Entrada do SIGER para acompanhar e responder a esta demanda.</p>
                                        """
                                        enviar_email_notificacao_siger(emails_dest, assunto_e, corpo_html)

                                    st.success(f"✅ Ação nº {prox_seq} cadastrada e direcionada para a Caixa de Entrada da unidade '{unidade_resp_sel}'!")
                                    st.rerun()
                                except Exception as e:
                                    st.error(f"Erro ao salvar ação no banco de dados: {e}")

# ---------------------------------------------------------
# PÁGINA: CADASTROS
# ---------------------------------------------------------
elif st.session_state.pagina_atual == "Cadastros":
    sub = st.session_state.sub_pagina_atual or "Unidades"

    # 1. SUBPÁGINA: UNIDADES
    if sub == "Unidades" and pode("cad_unidades", "acesso"):
        st.title("🏢 Unidades")
        tab_list_unid, tab_novo_unid = st.tabs(["🔍 Unidades Cadastradas", "➕ Nova Unidade"])
        
        with tab_list_unid:
            try:
                resposta_unid = supabase.table("unidades").select("*").order("sigla").execute()
                dados_unid = resposta_unid.data
                
                if dados_unid:
                    st.write(f"Total de unidades cadastradas: **{len(dados_unid)}**")
                    for item in dados_unid:
                        sigla_item = str(item['sigla']).strip()
                        nome_item = item.get('nome_extenso', '')
                        tipo_exibicao = item.get('tipo_unidade', 'Não informado')
                        email_item = item.get('email_unidade', '')
                        
                        with st.expander(f"📍 **{sigla_item}** | {nome_item} ({tipo_exibicao})"):
                            col_info, col_acoes = st.columns([3, 1])
                            with col_info:
                                st.write(f"**Sigla:** {sigla_item}")
                                st.write(f"**Nome por Extenso:** {nome_item}")
                                st.write(f"**Tipo da Unidade:** {tipo_exibicao}")
                                st.write(f"**E-mail da Unidade:** `{email_item or 'Não informado'}`")
                            
                            with col_acoes:
                                if pode("cad_unidades", "alterar"):
                                    modal_edit = st.popover("✏️ Editar")
                                    with modal_edit:
                                        st.markdown("### Editar Unidade")
                                        with st.form(f"form_edit_unid_{sigla_item}"):
                                            edit_nome = st.text_input("Nome Extenso", value=nome_item)
                                            val_atual = item.get('tipo_unidade')
                                            idx_tipo = TIPOS_UNIDADE_OPCOES.index(val_atual) if val_atual in TIPOS_UNIDADE_OPCOES else 0
                                            edit_tipo = st.selectbox("Tipo da Unidade*", options=TIPOS_UNIDADE_OPCOES, index=idx_tipo)
                                            edit_email = st.text_input("E-mail Institucional da Unidade", value=email_item, placeholder="setor@instituicao.edu.br")
                                            
                                            if st.form_submit_button("💾 Salvar Alterações"):
                                                try:
                                                    supabase.table("unidades").update({
                                                        "nome_extenso": edit_nome,
                                                        "tipo_unidade": edit_tipo,
                                                        "email_unidade": edit_email.strip().lower() if edit_email else None
                                                    }).eq("sigla", sigla_item).execute()

                                                    # LOG DE AUDITORIA: ALTERAÇÃO DE UNIDADE
                                                    registrar_log_auditoria(
                                                        acao="ALTERACAO_UNIDADE",
                                                        detalhes=f"Unidade '{sigla_item}' alterada. Nome: {edit_nome}, Tipo: {edit_tipo}.",
                                                        unidade_sigla=sigla_item
                                                    )

                                                    st.toast("Unidade atualizada com sucesso!", icon="✅")
                                                    st.rerun()
                                                except Exception as e:
                                                    st.error(f"Erro ao atualizar: {e}")

                                if pode("cad_unidades", "excluir"):
                                    modal_del = st.popover("🗑️ Excluir")
                                    with modal_del:
                                        st.warning(f"Tem certeza que deseja excluir a unidade '{sigla_item}'?")
                                        if st.button("Confirmar Exclusão", key=f"btn_del_unid_{sigla_item}"):
                                            try:
                                                res_riscos = supabase.table("riscos").select("id").eq("unidade", sigla_item).execute()
                                                if res_riscos.data and len(res_riscos.data) > 0:
                                                    st.error(f"❌ Impossível excluir '{sigla_item}'. Existem {len(res_riscos.data)} risco(s) vinculados.")
                                                else:
                                                    supabase.table("unidades").delete().eq("sigla", sigla_item).execute()

                                                    # LOG DE AUDITORIA: EXCLUSÃO DE UNIDADE
                                                    registrar_log_auditoria(
                                                        acao="EXCLUSAO_UNIDADE",
                                                        detalhes=f"Unidade '{sigla_item}' ({nome_item}) foi excluída permanentemente.",
                                                        unidade_sigla=sigla_item
                                                    )

                                                    st.toast(f"Unidade '{sigla_item}' excluída!", icon="🗑")
                                                    st.rerun()
                                            except Exception as e:
                                                st.error(f"Erro ao tentar excluir: {e}")
                else:
                    st.info("Nenhuma unidade cadastrada.")
            except Exception as e:
                st.error(f"Erro ao carregar unidades: {e}")
                
        with tab_novo_unid:
            if not pode("cad_unidades", "incluir"):
                st.warning("Seu perfil de usuário possui acesso apenas de leitura para este cadastro.")
            else:
                with st.form("form_cadastrar_unidade", clear_on_submit=True):
                    col_u1, col_u2 = st.columns(2)
                    with col_u1:
                        sigla = st.text_input("Sigla da Unidade*", placeholder="Ex: PRAE, PRPGP, CCSH, REITORIA").upper().strip()
                        nome_extenso = st.text_input("Nome da Unidade por Extenso*", placeholder="Ex: Pró-Reitoria de Assuntos Estudantis")
                    with col_u2:
                        tipo_unidade_sel = st.selectbox("Tipo da Unidade*", options=TIPOS_UNIDADE_OPCOES)
                        email_unid_input = st.text_input("E-mail Institucional da Unidade", placeholder="Ex: prae@instituicao.edu.br")
                    
                    submitted_unid = st.form_submit_button("💾 Salvar Unidade")
                    
                    if submitted_unid:
                        if not sigla or not nome_extenso:
                            st.warning("Por favor, preencha a Sigla e o Nome por Extenso.")
                        else:
                            try:
                                supabase.table("unidades").insert({
                                    "sigla": sigla,
                                    "nome_extenso": nome_extenso,
                                    "tipo_unidade": tipo_unidade_sel,
                                    "email_unidade": email_unid_input.strip().lower() if email_unid_input else None
                                }).execute()

                                # LOG DE AUDITORIA: INCLUSÃO DE UNIDADE
                                registrar_log_auditoria(
                                    acao="INCLUSAO_UNIDADE",
                                    detalhes=f"Nova unidade cadastrada: '{sigla}' - {nome_extenso} ({tipo_unidade_sel}).",
                                    unidade_sigla=sigla
                                )

                                st.toast(f"✅ Unidade '{sigla}' registrada!", icon="🎉")
                                st.rerun()
                            except Exception as e:
                                st.error(f"Erro ao salvar unidade: {e}")

    # 2. SUBPÁGINA: OBJETIVOS ESTRATÉGICOS
    elif sub == "Objetivos Estratégicos" and pode("cad_objetivos", "acesso"):
        st.title("🎯 Objetivos Estratégicos")
        tab_oe_list, tab_oe_novo = st.tabs(["🔍 Objetivos Cadastrados", "➕ Novo Objetivo Estratégico"])
        
        with tab_oe_list:
            try:
                res_oe = supabase.table("objetivos_estrategicos").select("*").order("codigo").execute()
                dados_oe = res_oe.data or []
                
                if dados_oe:
                    st.write(f"Total de objetivos estratégicos cadastrados: **{len(dados_oe)}**")
                    for item in dados_oe:
                        cod_item = str(item['codigo']).strip()
                        desc_item = item.get('descricao', '')
                        desafio_item = item.get('desafio', '')
                        dimensao_item = item.get('dimensao', '')
                        gestao_item = item.get('gestao', '') or "Gestão Atual / Padrão"
                        is_ativo = item.get('ativo', True)
                        
                        st_badge = "🟢 Ativo (Gestão Vigente)" if is_ativo else "🔴 Inativo (Gestão Anterior)"
                        
                        with st.expander(f"🎯 **{cod_item}** | {desc_item[:70]}... | {st_badge}"):
                            st.write(f"**Código:** {cod_item}")
                            st.write(f"**Descrição:** {desc_item}")
                            st.write(f"**Desafio:** {desafio_item}")
                            st.write(f"**Dimensão:** {dimensao_item}")
                            st.write(f"**Gestão / PDI:** `{gestao_item}`")
                            st.write(f"**Status de Vigência:** {st_badge}")
                            
                            col_info, col_acoes = st.columns([1, 1])
                            with col_info:
                                if pode("cad_objetivos", "alterar"):
                                    pop_edit = st.popover("✏️ Editar")
                                    with pop_edit:
                                        st.markdown("### Editar Objetivo Estratégico")
                                        with st.form(f"form_edit_oe_{cod_item}"):
                                            e_desc = st.text_area("Descrição", value=desc_item)
                                            e_desafio = st.text_area("Desafio", value=desafio_item)
                                            e_dimensao = st.text_input("Dimensão", value=dimensao_item)
                                            e_gestao = st.text_input("Gestão / Ciclo PDI", value=gestao_item)
                                            e_ativo = st.checkbox("Ativo (Vigente para novos riscos)", value=is_ativo)
                                            
                                            if st.form_submit_button("💾 Salvar Alterações"):
                                                try:
                                                    supabase.table("objetivos_estrategicos").update({
                                                        "descricao": e_desc,
                                                        "desafio": e_desafio,
                                                        "dimensao": e_dimensao,
                                                        "gestao": e_gestao.strip() if e_gestao else None,
                                                        "ativo": e_ativo
                                                    }).eq("codigo", cod_item).execute()

                                                    # LOG DE AUDITORIA: ALTERAÇÃO DE OBJETIVO ESTRATÉGICO
                                                    registrar_log_auditoria(
                                                        acao="ALTERACAO_OBJETIVO",
                                                        detalhes=f"Objetivo Estratégico '{cod_item}' alterado. Dimensão: {e_dimensao}, Ativo: {e_ativo}."
                                                    )

                                                    st.success("Objetivo Estratégico atualizado!")
                                                    st.rerun()
                                                except Exception as e:
                                                    st.error(f"Erro ao atualizar objetivo estratégico: {e}")

                            with col_acoes:
                                if pode("cad_objetivos", "excluir"):
                                    pop_del = st.popover("🗑️ Opções / Excluir")
                                    with pop_del:
                                        st.caption("ℹ️ Caso este objetivo já tenha riscos vinculados de gestões anteriores, altere o status para **Inativo** em vez de excluir.")
                                        if is_ativo:
                                            if st.button("🔴 Inativar Objetivo", key=f"btn_inativar_oe_{cod_item}"):
                                                try:
                                                    supabase.table("objetivos_estrategicos").update({"ativo": False}).eq("codigo", cod_item).execute()

                                                    # LOG DE AUDITORIA: INATIVAÇÃO DE OBJETIVO ESTRATÉGICO
                                                    registrar_log_auditoria(
                                                        acao="INATIVACAO_OBJETIVO",
                                                        detalhes=f"Objetivo Estratégico '{cod_item}' foi inativado."
                                                    )

                                                    st.toast("Objetivo marcado como inativo!", icon="🔴")
                                                    st.rerun()
                                                except Exception as e:
                                                    st.error(f"Erro ao inativar: {e}")
                                        else:
                                            if st.button("🟢 Reativar Objetivo", key=f"btn_ativar_oe_{cod_item}"):
                                                try:
                                                    supabase.table("objetivos_estrategicos").update({"ativo": True}).eq("codigo", cod_item).execute()

                                                    # LOG DE AUDITORIA: REATIVAÇÃO DE OBJETIVO ESTRATÉGICO
                                                    registrar_log_auditoria(
                                                        acao="REATIVACAO_OBJETIVO",
                                                        detalhes=f"Objetivo Estratégico '{cod_item}' foi reativado."
                                                    )

                                                    st.toast("Objetivo reativado!", icon="🟢")
                                                    st.rerun()
                                                except Exception as e:
                                                    st.error(f"Erro ao reativar: {e}")
                                                    
                                        st.divider()
                                        st.warning(f"Deseja excluir permanentemente o objetivo '{cod_item}'?")
                                        if st.button("Confirmar Exclusão Definitiva", key=f"btn_del_oe_{cod_item}"):
                                            try:
                                                res_vinc = supabase.table("riscos").select("id").eq("objetivo_estrategico", cod_item).execute()
                                                if res_vinc.data and len(res_vinc.data) > 0:
                                                    st.error(f"❌ Impossível excluir. Existem {len(res_vinc.data)} risco(s) vinculados a este objetivo.")
                                                else:
                                                    supabase.table("objetivos_estrategicos").delete().eq("codigo", cod_item).execute()

                                                    # LOG DE AUDITORIA: EXCLUSÃO DE OBJETIVO ESTRATÉGICO
                                                    registrar_log_auditoria(
                                                        acao="EXCLUSAO_OBJETIVO",
                                                        detalhes=f"Objetivo Estratégico '{cod_item}' ({desc_item[:60]}...) foi excluído permanentemente."
                                                    )

                                                    st.success(f"Objetivo '{cod_item}' excluído com sucesso!")
                                                    st.rerun()
                                            except Exception as e:
                                                st.error(f"Erro ao excluir objetivo estratégico: {e}")
                else:
                    st.info("Nenhum objetivo estratégico cadastrado no banco de dados.")
            except Exception as e:
                st.error(f"Erro ao carregar objetivos estratégicos: {e}")

        with tab_oe_novo:
            if not pode("cad_objetivos", "incluir"):
                st.warning("Seu perfil de usuário possui acesso apenas de leitura para este cadastro.")
            else:
                with st.form("form_cadastrar_oe", clear_on_submit=True):
                    col_oe1, col_oe2 = st.columns([1, 2])
                    with col_oe1:
                        new_codigo = st.text_input("Código*", placeholder="Ex: OE01, OE-02").upper().strip()
                        new_dimensao = st.text_input("Dimensão*", placeholder="Ex: Governança, Ensino, Infraestrutura")
                        new_gestao = st.text_input("Gestão / Ciclo PDI", placeholder="Ex: Gestão 2021-2025, PDI 2026-2030")
                    with col_oe2:
                        new_descricao = st.text_area("Descrição*", placeholder="Descreva o Objetivo Estratégico...")
                    
                    new_desafio = st.text_area("Desafio*", placeholder="Descreva o Desafio associado...")
                    new_ativo = st.checkbox("Ativo (Disponível para novos riscos da gestão atual)", value=True)
                    
                    submitted_oe = st.form_submit_button("💾 Salvar Objetivo Estratégico")
                    
                    if submitted_oe:
                        if not new_codigo or not new_descricao or not new_desafio or not new_dimensao:
                            st.warning("Por favor, preencha todos os campos obrigatórios do formulário.")
                        else:
                            try:
                                supabase.table("objetivos_estrategicos").insert({
                                    "codigo": new_codigo,
                                    "descricao": new_descricao,
                                    "desafio": new_desafio,
                                    "dimensao": new_dimensao,
                                    "gestao": new_gestao.strip() if new_gestao else None,
                                    "ativo": new_ativo
                                }).execute()

                                # LOG DE AUDITORIA: INCLUSÃO DE OBJETIVO ESTRATÉGICO
                                registrar_log_auditoria(
                                    acao="INCLUSAO_OBJETIVO",
                                    detalhes=f"Novo Objetivo Estratégico registrado: '{new_codigo}' - {new_dimensao}."
                                )

                                st.success(f"✅ Objetivo Estratégico '{new_codigo}' cadastrado com sucesso!")
                                st.rerun()
                            except Exception as e:
                                st.error(f"Erro ao cadastrar objetivo estratégico: {e}")

    # 3. SUBPÁGINA: CATEGORIAS DE RISCO
    elif sub == "Categorias de Risco" and pode("cad_categorias", "acesso"):
        st.title("🏷️ Categorias de Risco")
        tab_cat_list, tab_cat_nova = st.tabs(["🔍 Categorias Cadastradas", "➕ Nova Categoria"])
        
        with tab_cat_list:
            try:
                res_cat = supabase.table("categorias_riscos").select("*").order("tipo").execute()
                dados_cat = res_cat.data or []
                
                if dados_cat:
                    st.write(f"Total de categorias registradas: **{len(dados_cat)}**")
                    for c_item in dados_cat:
                        cid = c_item["id"]
                        ctipo = c_item.get("tipo", "")
                        csub = c_item.get("sub_tipo", "")
                        cdet = c_item.get("detalhamento", "")

                        # Título do expander exibindo os 3 níveis completos
                        rotulo_3_niveis = f"🏷️ **{ctipo}** / {csub} / {cdet}" if cdet else f"🏷️ **{ctipo}** / {csub}"

                        with st.expander(rotulo_3_niveis):
                            st.write(f"**1º Nível (Tipo):** {ctipo}")
                            st.write(f"**2º Nível (Subtipo):** {csub}")
                            st.write(f"**3º Nível (Detalhamento):** {cdet or '-'}")
                            st.caption(f"Criado em: {formatar_data_hora_br(c_item.get('created_at') or c_item.get('criado_em'))}")
                            
                            col_c_edit, col_c_del = st.columns([1, 1])
                            with col_c_edit:
                                if pode("cad_categorias", "alterar"):
                                    pop_edit_cat = st.popover("✏️ Editar")
                                    with pop_edit_cat:
                                        with st.form(f"form_edit_cat_{cid}"):
                                            e_tipo = st.text_input("Tipo", value=ctipo)
                                            e_sub = st.text_input("Subtipo", value=csub)
                                            e_det = st.text_area("Detalhamento", value=cdet)
                                            
                                            if st.form_submit_button("💾 Salvar Alterações"):
                                                try:
                                                    supabase.table("categorias_riscos").update({
                                                        "tipo": e_tipo,
                                                        "sub_tipo": e_sub,
                                                        "detalhamento": e_det
                                                    }).eq("id", cid).execute()

                                                    # LOG DE AUDITORIA: ALTERAÇÃO DE CATEGORIA DE RISCO
                                                    registrar_log_auditoria(
                                                        acao="ALTERACAO_CATEGORIA",
                                                        detalhes=f"Categoria ID #{cid} alterada para '{e_tipo} / {e_sub}'."
                                                    )

                                                    st.success("Categoria atualizada!")
                                                    st.rerun()
                                                except Exception as e:
                                                    st.error(f"Erro ao atualizar categoria: {e}")

                            with col_c_del:
                                if pode("cad_categorias", "excluir"):
                                    pop_del_cat = st.popover("🗑️ Excluir")
                                    with pop_del_cat:
                                        st.warning(f"Deseja excluir a categoria '{ctipo} / {csub}'?")
                                        if st.button("Confirmar Exclusão", key=f"btn_del_cat_{cid}"):
                                            try:
                                                res_vinc_c = supabase.table("riscos").select("id").eq("categoria_risco", cid).execute()
                                                if res_vinc_c.data and len(res_vinc_c.data) > 0:
                                                    st.error(f"❌ Impossível excluir. Existem {len(res_vinc_c.data)} risco(s) vinculados a esta categoria.")
                                                else:
                                                    supabase.table("categorias_riscos").delete().eq("id", cid).execute()

                                                    # LOG DE AUDITORIA: EXCLUSÃO DE CATEGORIA DE RISCO
                                                    registrar_log_auditoria(
                                                        acao="EXCLUSAO_CATEGORIA",
                                                        detalhes=f"Categoria ID #{cid} ({ctipo} / {csub}) foi excluída permanentemente."
                                                    )

                                                    st.success("Categoria excluída com sucesso!")
                                                    st.rerun()
                                            except Exception as e:
                                                st.error(f"Erro ao excluir categoria: {e}")
                else:
                    st.info("Nenhuma categoria cadastrada.")
            except Exception as e:
                st.error(f"Erro ao carregar categorias de risco: {e}")
                
        with tab_cat_nova:
            if not pode("cad_categorias", "incluir"):
                st.warning("Seu perfil de usuário possui acesso apenas de leitura para este cadastro.")
            else:
                with st.form("form_nova_categoria", clear_on_submit=True):
                    col_cat1, col_cat2 = st.columns(2)
                    with col_cat1:
                        new_tipo = st.text_input("Tipo*", placeholder="Ex: Operacional, Financeiro, Estratégico")
                    with col_cat2:
                        new_sub_tipo = st.text_input("Subtipo*", placeholder="Ex: Gestão Orçamentária, Recursos Humanos")
                    
                    new_detalhamento = st.text_area("Detalhamento", placeholder="Descrição detalhada dos riscos abrangidos nesta categoria...")
                    
                    if st.form_submit_button("💾 Salvar Categoria"):
                        if not new_tipo or not new_sub_tipo:
                            st.warning("Preencha o Tipo e o Subtipo da categoria.")
                        else:
                            try:
                                supabase.table("categorias_riscos").insert({
                                    "tipo": new_tipo,
                                    "sub_tipo": new_sub_tipo,
                                    "detalhamento": new_detalhamento
                                }).execute()

                                # LOG DE AUDITORIA: INCLUSÃO DE CATEGORIA DE RISCO
                                registrar_log_auditoria(
                                    acao="INCLUSAO_CATEGORIA",
                                    detalhes=f"Nova Categoria registrada: '{new_tipo} / {new_sub_tipo}'."
                                )

                                st.success("✅ Categoria de risco registrada com sucesso!")
                                st.rerun()
                            except Exception as e:
                                st.error(f"Erro ao cadastrar categoria: {e}")

    # 4. SUBPÁGINA: DOCUMENTOS DA BIBLIOTECA
    elif sub == "Documentos da Biblioteca" and pode("cad_doc_biblioteca", "acesso"):
        st.title("📚 Documentos da Biblioteca")
        tab_b_list, tab_b_novo = st.tabs(["🔍 Documentos Cadastrados", "➕ Enviar Novo Documento PDF"])
        
        with tab_b_list:
            try:
                res_docs = supabase.table("biblioteca").select("*").order("id", desc=True).execute()
                list_docs = res_docs.data or []
                
                if list_docs:
                    st.write(f"Total de documentos na biblioteca: **{len(list_docs)}**")
                    for d in list_docs:
                        doc_id = d["id"]
                        d_titulo = d.get("titulo", "Sem título")
                        d_desc = d.get("descricao", "")
                        d_url = d.get("url_publica", "#")
                        d_arq = d.get("nome_arquivo", "")
                        
                        with st.expander(f"📄 **{d_titulo}**"):
                            st.write(f"**Descrição:** {d_desc or 'Sem descrição'}")
                            st.write(f"**Nome do Arquivo:** {d_arq}")
                            st.caption(f"Data do Upload: {formatar_data_hora_br(d.get('data_upload'))}")
                            
                            col_b_act1, col_b_act2 = st.columns([1, 1])
                            with col_b_act1:
                                st.link_button("📥 Abrir / Download PDF", d_url)
                            with col_b_act2:
                                if pode("cad_doc_biblioteca", "excluir"):
                                    pop_del_doc = st.popover("🗑 Excluir Documento")
                                    with pop_del_doc:
                                        st.warning(f"Deseja remover o documento '{d_titulo}'?")
                                        if st.button("Confirmar Exclusão", key=f"btn_del_doc_{doc_id}"):
                                            try:
                                                if d_arq:
                                                    try:
                                                        supabase.storage.from_("biblioteca_documentos").remove([d_arq])
                                                    except Exception:
                                                        pass
                                                supabase.table("biblioteca").delete().eq("id", doc_id).execute()

                                                # LOG DE AUDITORIA: EXCLUSÃO DE DOCUMENTO DA BIBLIOTECA
                                                registrar_log_auditoria(
                                                    acao="EXCLUSAO_BIBLIOTECA",
                                                    detalhes=f"Documento ID #{doc_id} ('{d_titulo}') excluído da biblioteca."
                                                )

                                                st.success("Documento excluído com sucesso!")
                                                st.rerun()
                                            except Exception as e:
                                                st.error(f"Erro ao excluir documento: {e}")
                else:
                    st.info("Nenhum documento cadastrado na biblioteca.")
            except Exception as e:
                st.error(f"Erro ao carregar biblioteca de documentos: {e}")

        with tab_b_novo:
            if not pode("cad_doc_biblioteca", "incluir"):
                st.warning("Seu perfil de usuário possui acesso apenas de leitura para enviar documentos.")
            else:
                with st.form("form_upload_doc_biblioteca", clear_on_submit=True):
                    doc_titulo = st.text_input("Título do Documento / Normativa*")
                    doc_desc = st.text_area("Descrição do Conteúdo")
                    doc_file = st.file_uploader("Selecione o arquivo PDF*", type=["pdf"])
                    
                    if st.form_submit_button("📤 Salvar e Publicar Documento"):
                        if not doc_titulo or not doc_file:
                            st.warning("Preencha o título e selecione um arquivo PDF.")
                        else:
                            try:
                                nome_arquivo_saneado = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{doc_file.name.replace(' ', '_')}"
                                bytes_pdf = doc_file.getvalue()
                                
                                bucket_bib = supabase.storage.from_("biblioteca_documentos")
                                bucket_bib.upload(nome_arquivo_saneado, bytes_pdf, {"content-type": "application/pdf"})
                                public_url_pdf = bucket_bib.get_public_url(nome_arquivo_saneado)
                                
                                supabase.table("biblioteca").insert({
                                    "titulo": doc_titulo,
                                    "descricao": doc_desc,
                                    "nome_arquivo": nome_arquivo_saneado,
                                    "url_publica": public_url_pdf,
                                    "data_upload": datetime.now().isoformat()
                                }).execute()

                                # LOG DE AUDITORIA: INCLUSÃO DE DOCUMENTO DA BIBLIOTECA
                                registrar_log_auditoria(
                                    acao="INCLUSAO_BIBLIOTECA",
                                    detalhes=f"Novo documento publicado na biblioteca: '{doc_titulo}' ({nome_arquivo_saneado})."
                                )

                                st.success("✅ Documento publicado com sucesso na biblioteca!")
                                st.rerun()
                            except Exception as e:
                                st.error(f"Erro ao enviar documento para a biblioteca: {e}")

# ---------------------------------------------------------
# PÁGINA: DASHBOARDS
# ---------------------------------------------------------
elif st.session_state.pagina_atual == "Dashboards":
    sub_dash = st.session_state.sub_pagina_atual or "Acompanhamento Individual de Riscos"

    # 1. TELA: ACOMPANHAMENTO INDIVIDUAL DE RISCOS
    if sub_dash == "Acompanhamento Individual de Riscos":
        if not pode("dash_acomp", "acesso"):
            st.warning("Seu perfil de usuário não possui permissão para acessar o Acompanhamento Individual de Riscos.")
        else:
            st.title("📌 Acompanhamento Individual de Riscos")
            st.caption("Painel gerencial do risco selecionado com métricas, matriz 5x5, evolução histórica e ações de mitigação.")
            
            unidade_usuario = usr_atual.get("unidade")
            pode_ver_outras = pode("dash_acomp", "ver_outras_unidades")

            try:
                query_r = supabase.table("riscos").select("*, integracoes_sistemas(nome_sistema, dados_compartilhados, ultima_sincronizacao)").order("id", desc=True)
                
                if not is_admin and not pode_ver_outras and unidade_usuario:
                    query_r = query_r.eq("unidade", unidade_usuario)
                    
                res_riscos = query_r.execute()
                lista_riscos = res_riscos.data or []
            except Exception as e:
                st.error(f"Erro ao carregar lista de riscos: {e}")
                lista_riscos = []

            if not lista_riscos:
                st.info("Nenhum risco cadastrado para acompanhamento.")
            else:
                mapa_riscos_mon = {f"Risco #{r['id']} | {r['unidade']} - {r['evento'][:55]}...": r for r in lista_riscos}
                
                col_sel_r, col_exp_excel, col_exp_pdf = st.columns([3, 1, 1])
                
                with col_sel_r:
                    risco_sel_label = st.selectbox("🎯 Selecione o Risco para Análise Painel 360°:", list(mapa_riscos_mon.keys()))
                
                risco_obj = mapa_riscos_mon[risco_sel_label]
                r_id = risco_obj["id"]

                try:
                    res_ac_mon = supabase.table("acoes_tratamento").select("*").eq("risco_id", r_id).order("numero_sequencial").execute()
                    df_ac_mon = pd.DataFrame(res_ac_mon.data or [])
                except Exception:
                    df_ac_mon = pd.DataFrame()

                try:
                    res_hist = supabase.table("avaliacoes_risco").select("*").eq("risco_id", r_id).order("created_at", desc=False).execute()
                    df_hist_eval = pd.DataFrame(res_hist.data or [])
                except Exception:
                    df_hist_eval = pd.DataFrame()

                if df_hist_eval is None:
                    df_hist_eval = pd.DataFrame()

                excel_bytes = gerar_excel_acompanhamento_risco(risco_obj, df_ac_mon, df_hist_eval)
                pdf_bytes = gerar_relatorio_pdf_risco(risco_obj, df_hist_eval, df_ac_mon)

                with col_exp_excel:
                    st.write("")
                    st.write("")
                    st.download_button(
                        label="📊 Exportar Excel",
                        data=excel_bytes,
                        file_name=f"acompanhamento_risco_{r_id}.xlsx",
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        use_container_width=True
                    )

                with col_exp_pdf:
                    st.write("")
                    st.write("")
                    st.download_button(
                        label="📄 Exportar PDF",
                        data=pdf_bytes,
                        file_name=f"relatorio_risco_{r_id}.pdf",
                        mime="application/pdf",
                        use_container_width=True
                    )

                st_risco_atual = risco_obj.get("situacao_status", "Identificado")
                data_prox_rev = risco_obj.get("proxima_revisao") or risco_obj.get("data_proxima_revisao")
                sit_revisao = calcular_situacao_revisao_risco(data_prox_rev, status_risco=st_risco_atual)
                
                tot_acoes_r = len(df_ac_mon)
                if not df_ac_mon.empty:
                    acoes_concluidas_r = sum(1 for _, row in df_ac_mon.iterrows() if row.get("status_status") == "Concluída" or row.get("status_acao") == "Concluída")
                    acoes_atrasadas_r = sum(
                        1 for _, row in df_ac_mon.iterrows()
                        if calcular_situacao_prazo_acao(row.get("status_acao"), row.get("previsao_data_conclusao")) == "⚠️ Atrasada"
                    )
                    iet_r = calcular_iet(df_ac_mon)
                    icp_r = calcular_icp(df_ac_mon)
                    pct_conc_r = round(float((acoes_concluidas_r / tot_acoes_r) * 100), 2) if tot_acoes_r > 0 else 0.0
                    itr_r = calcular_itr(iet_r, pct_conc_r, icp_r)
                else:
                    acoes_concluidas_r = 0
                    acoes_atrasadas_r = 0
                    iet_r = 0.0
                    icp_r = 100.0
                    pct_conc_r = 0.0
                    itr_r = 0.0

                iar_info = calcular_iar_risco(
                    nivel_risco=risco_obj.get("nivel_risco", 1),
                    acoes_atrasadas=acoes_atrasadas_r,
                    total_acoes=tot_acoes_r,
                    situacao_revisao=sit_revisao
                )

                st.divider()

                # ---------------------------------------------------------
                # CABEÇALHO DO RISCO COM 2 QUADROS SEPARADOS À DIREITA
                # ---------------------------------------------------------
                col_hdr1, col_hdr2 = st.columns([2.2, 1.8])
                
                with col_hdr1:
                    st.markdown(f"### 🛡️ Risco #{r_id}: {risco_obj.get('evento')}")
                    st.markdown(f"**Unidade Responsável:** `{risco_obj.get('unidade')}` | **Gestor:** `{risco_obj.get('gestor_risco', '-')}`")
                    st.markdown(f"**Causa:** {risco_obj.get('causa', '-')}")
                    st.markdown(f"**Consequência:** {risco_obj.get('consequencia', '-')}")

                with col_hdr2:
                    # 1. QUADRO DE DATAS E REVISÃO
                    if st_risco_atual in ["Encerrado", "Cancelado"]:
                        prox_rev_display = f"- (`{sit_revisao}`)"
                    elif data_prox_rev:
                        prox_rev_display = f"{formatar_data_br(data_prox_rev)} (`{sit_revisao}`)"
                    else:
                        prox_rev_display = f"`{sit_revisao}`"

                    st.info(f"""
                    📅 **Data de Identificação:** {formatar_data_br(risco_obj.get('data_identificacao'))}  
                    🔄 **Periodicidade:** {risco_obj.get('periodicidade_revisao') or 'Não informada'}  
                    📆 **Próxima Revisão:** {prox_rev_display}
                    """)

                    # 2. QUADRO SEPARADO EXCLUSIVO PARA O KRI
                    info_kri = risco_obj.get("integracoes_sistemas")
                    if info_kri:
                        nome_sys = info_kri.get("nome_sistema", "Sistema Externo")
                        dados_kri = str(info_kri.get("dados_compartilhados", ""))
                        dt_sinc_kri = formatar_data_hora_br(info_kri.get("ultima_sincronizacao"))
                        
                        # Sanitização estrita da string (remove **, arruma 'R ' para 'R$')
                        dados_kri_clean = (
                            dados_kri.replace("**", "")
                            .replace("R ", "R$ ")
                            .replace("R$R$", "R$")
                        )

                        label_kri = info_kri.get("label_kri") or "Indicador KRI"

                        if "|" in dados_kri_clean:
                            p = dados_kri_clean.split("|")
                            val_kri_exibir = p[2].strip() if len(p) > 2 else p[1].strip()
                            txt_resumo_kri = f"{label_kri}: **{val_kri_exibir}**"
                        else:
                            txt_resumo_kri = dados_kri_clean

                        st.info(f"""
                        🔌 **KRI Conectado ({nome_sys})**  
                        📊 {txt_resumo_kri}  
                        🕒 *Sincronizado em: {dt_sinc_kri}*
                        """)

                st.markdown("#### 📊 Painel Integrado de Indicadores")
                
                nivel_val = risco_obj.get('nivel_risco', 1)
                cor_nivel_str = "🔴 Crítico" if nivel_val >= 15 else "🟡 Médio" if nivel_val >= 8 else "🟢 Baixo"

                # ---------------------------------------------------------
                # DIVISÃO DA TELA AO MEIO EM DOIS QUADROS IDÊNTICOS (1:1)
                # ---------------------------------------------------------
                col_quadro_esq, col_quadro_dir = st.columns([1, 1])

                # ---------------------------------------------------------
                # QUADRO 1 (ESQUERDA): ÍNDICES OPERACIONAIS E DE CRITICIDADE
                # ---------------------------------------------------------
                with col_quadro_esq:
                    with st.container(border=True):
                        st.markdown(
                            """
                            <div style="background-color: #f0f4f9; padding: 12px; border-radius: 8px; border-left: 5px solid #002147; margin-bottom: 5px;">
                                <span style="font-weight: bold; color: #002147; font-size: 1rem;">📊 Índices Operacionais e de Criticidade</span>
                            </div>
                            """, 
                            unsafe_allow_html=True
                        )
                        
                        # Linha 1: Nível do Risco e Total de Ações
                        col_v1, col_v2 = st.columns(2)
                        with col_v1:
                            st.metric(
                                label="Nível do Risco", 
                                value=f"{nivel_val}", 
                                delta=cor_nivel_str,
                                help="Criticidade do Risco calculada pelo produto da Probabilidade x Impacto."
                            )
                        with col_v2:
                            st.metric(
                                label="Total de Ações", 
                                value=tot_acoes_r,
                                help="Quantidade total de ações de mitigação cadastradas para este risco."
                            )

                        st.write("") # Separação interna proporcional

                        # Linha 2: Concluídas e Atrasadas
                        col_v3, col_v4 = st.columns(2)
                        with col_v3:
                            st.metric(
                                label="Ações Concluídas", 
                                value=acoes_concluidas_r,
                                help="Quantidade de ações de mitigação finalizadas com 100% de execução."
                            )
                        with col_v4:
                            st.metric(
                                label="Ações Atrasadas", 
                                value=acoes_atrasadas_r,
                                help="Quantidade de ações cujo prazo previsto de conclusão expirou."
                            )

                # ---------------------------------------------------------
                # QUADRO 2 (DIREITA): ÍNDICES GERENCIAIS DE DESEMPENHO E ATENÇÃO
                # ---------------------------------------------------------
                with col_quadro_dir:
                    with st.container(border=True):
                        st.markdown(
                            """
                            <div style="background-color: #f0f4f9; padding: 12px; border-radius: 8px; border-left: 5px solid #002147; margin-bottom: 5px;">
                                <span style="font-weight: bold; color: #002147; font-size: 1rem;">🎯 Índices Gerenciais de Desempenho e Atenção</span>
                            </div>
                            """, 
                            unsafe_allow_html=True
                        )
                        
                        # Linha 1: IET e ICP
                        col_ind1, col_ind2 = st.columns(2)
                        with col_ind1:
                            st.metric(
                                label="Execução do Tratamento (IET)", 
                                value=f"{iet_r}%", 
                                help="Índice de Execução do Tratamento: Mede o percentual médio de execução das ações de mitigação cadastradas.\n\nFórmula: (Soma do % de Conclusão das Ações / Total de Ações)"
                            )
                        with col_ind2:
                            st.metric(
                                label="Cumprimento de Prazos (ICP)", 
                                value=f"{icp_r}%", 
                                help="Índice de Cumprimento de Prazos: Avalia a proporção de ações que estão dentro do prazo previsto.\n\nFórmula: ((Ações no Prazo / Total de Ações) * 100)"
                            )

                        st.write("") # Separação interna proporcional

                        # Linha 2: ITR e IAR
                        col_ind3, col_ind4 = st.columns(2)
                        with col_ind3:
                            st.metric(
                                label="Tratamento do Risco (ITR)", 
                                value=f"{itr_r}%", 
                                help="Índice de Tratamento do Risco: Métrica consolidada que combina a taxa de execução, conclusão total e aderência aos prazos.\n\nFórmula: Ponderação entre Execução, Conclusão Total e Cumprimento de Prazos"
                            )
                        with col_ind4:
                            st.metric(
                                label="Atenção ao Risco (IAR)", 
                                value=f"{iar_info['iar_score']} pts", 
                                delta=f"{iar_info['classificacao']}",
                                help="Índice de Atenção ao Risco (0 a 100 pts): Algoritmo de priorização gerencial composto pela soma de 3 fatores: Criticidade do Risco (máx. 40 pts) + Ações Atrasadas (máx. 40 pts) + Revisão Temporal Atrasada (máx. 20 pts)."
                            )

                st.divider()

                # ---------------------------------------------------------
                # SEÇÃO DE ANÁLISE GRÁFICA: MATRIZ 5X5 E EVOLUÇÃO HISTÓRICA
                # ---------------------------------------------------------
                id_kri_conectado = risco_obj.get("indicador_id")

                # Define a divisão da tela: 33/33/33 se houver KRI, ou 50/50 se não houver KRI
                if id_kri_conectado:
                    col_sec1, col_sec2, col_sec3 = st.columns([1, 1, 1])
                else:
                    col_sec1, col_sec2 = st.columns([1, 1])
                    col_sec3 = None

                # COLUNA 1: MATRIZ DE RISCO 5X5 INDIVIDUAL
                with col_sec1:
                    st.markdown("### 🎲 Matriz de Risco 5x5")
                    st.caption("Destaque dinâmico na célula ocupada pelo risco.")
                    prob_atual = int(risco_obj.get("probabilidade") or 1)
                    imp_atual = int(risco_obj.get("impacto") or 1)
                    
                    renderizar_matriz_risco_5x5(prob_atual, imp_atual, r_id)

                # COLUNA 2: EVOLUÇÃO HISTÓRICA DAS AVALIAÇÕES
                with col_sec2:
                    st.markdown("### 📈 Evolução das Avaliações")
                    import plotly.express as px
                    
                    if not df_hist_eval.empty:
                        df_chart = df_hist_eval.copy()
                        col_dt = 'created_at' if 'created_at' in df_chart.columns else 'data_avaliacao'
                        
                        # Converte respeitando fuso horário e formatos variados (ISO8601)
                        df_chart['datetime_parsed'] = pd.to_datetime(df_chart[col_dt], format='ISO8601', utc=True, errors='coerce')
                        if 'id' in df_chart.columns:
                            df_chart = df_chart.sort_values(by=['datetime_parsed', 'id'], ascending=[True, True])
                        else:
                            df_chart = df_chart.sort_values(by='datetime_parsed', ascending=True)

                        # Converte para horário de Brasília (UTC-3) antes de formatar
                        df_chart['datetime_br'] = df_chart['datetime_parsed'].dt.tz_convert('America/Sao_Paulo')
                        df_chart['Data'] = df_chart['datetime_br'].dt.strftime('%d/%m/%Y %H:%M')

                        fig_eval = px.line(
                            df_chart,
                            x='Data',
                            y='nivel_risco',
                            labels={'nivel_risco': 'Nível de Risco', 'Data': 'Data/Hora'},
                            markers=True
                        )
                        fig_eval.update_traces(line_color='#002147', line_width=2.5)
                        fig_eval.update_layout(
                            margin=dict(l=10, r=10, t=10, b=10),
                            xaxis=dict(type='category', categoryorder='array', categoryarray=df_chart['Data'].tolist(), tickangle=-90),
                            yaxis=dict(range=[0, 26], dtick=5),
                            hovermode="x unified"
                        )
                        st.plotly_chart(fig_eval, use_container_width=True)
                    else:
                        st.caption("Sem histórico de reavaliações. Ponto inicial:")
                        data_ident_str = formatar_data_br(risco_obj.get('data_identificacao'))
                        df_ponto_unico = pd.DataFrame({
                            "Data": [data_ident_str],
                            "Nível de Risco": [nivel_val]
                        })
                        fig_unico = px.line(
                            df_ponto_unico,
                            x='Data',
                            y='Nível de Risco',
                            markers=True
                        )
                        fig_unico.update_traces(line_color='#002147', line_width=2.5)
                        fig_unico.update_layout(
                            margin=dict(l=10, r=10, t=10, b=10),
                            xaxis=dict(type='category'),
                            yaxis=dict(range=[0, 26], dtick=5)
                        )
                        st.plotly_chart(fig_unico, use_container_width=True)

                # COLUNA 3 (OPCIONAL): EVOLUÇÃO HISTÓRICA DO INDICADOR (KRI)
                if col_sec3 and id_kri_conectado:
                    with col_sec3:
                        try:
                            import plotly.express as px

                            nome_kri_conectado = info_kri.get("nome_sistema", "KRI") if info_kri else "KRI"
                            st.markdown(f"### 📈 Evolução do Indicador")
                            
                            res_hist_kri = supabase.table("historico_kri")\
                                .select("data_medicao, valor_principal, valor_secundario")\
                                .eq("integracao_id", id_kri_conectado)\
                                .order("data_medicao", desc=False)\
                                .execute()
                            
                            df_hk = pd.DataFrame(res_hist_kri.data or [])
                            if not df_hk.empty:
                                df_hk['dt_parsed'] = pd.to_datetime(df_hk['data_medicao'], errors='coerce')
                                df_hk = df_hk.sort_values(by='dt_parsed', ascending=True)
                                df_hk['Data'] = df_hk['dt_parsed'].dt.strftime('%d/%m/%Y %H:%M')
                                
                                df_hk['indicador_calculado'] = df_hk.apply(
                                    lambda r: (r['valor_secundario'] / r['valor_principal']) if (r['valor_principal'] and r['valor_principal'] > 0) else r['valor_secundario'],
                                    axis=1
                                )
                                
                                fig_kri = px.line(
                                    df_hk, 
                                    x='Data', 
                                    y='indicador_calculado',
                                    labels={'indicador_calculado': f'{nome_kri_conectado}', 'Data': 'Data/Hora'},
                                    markers=True
                                )
                                
                                fig_kri.update_traces(line_color='#002147', line_width=2.5)
                                fig_kri.update_layout(
                                    margin=dict(l=10, r=10, t=10, b=10),
                                    xaxis_tickangle=-90,
                                    yaxis=dict(autorange=True),
                                    hovermode="x unified"
                                )
                                
                                st.plotly_chart(fig_kri, use_container_width=True)
                            else:
                                st.caption("Nenhum histórico KRI gravado até o momento.")
                        except Exception as e_kri_chart:
                            st.caption(f"Não foi possível carregar o gráfico do KRI: {e_kri_chart}")

                st.divider()

                # ---------------------------------------------------------
                # PONTOS DE ATENÇÃO E ALERTAS AUTOMÁTICOS INTERATIVOS
                # ---------------------------------------------------------
                st.markdown("### ⚠️ Pontos de Atenção e Alertas Automáticos")
                
                tem_alertas = False

                # 1. ALERTA: RISCO CRÍTICO SEM AÇÕES
                if nivel_val >= 15 and tot_acoes_r == 0:
                    tem_alertas = True
                    with st.expander("🔴 **Risco Crítico sem Ações:** O risco possui nível crítico (≥ 15) mas nenhuma ação de mitigação cadastrada."):
                        st.write("Nenhuma ação de mitigação foi vinculada a este risco até o momento.")
                        if pode("gr_acoes", "incluir"):
                            st.info("💡 **Recomendação:** Acesse a tela de *Gestão de Riscos > Ações de Tratamento* para cadastrar um plano de ação.")

                # 2. ALERTA: REVISÃO TEMPORAL ATRASADA
                if sit_revisao == "Atrasada":
                    tem_alertas = True
                    with st.expander("⏰ **Revisão Temporal Atrasada:** A data da próxima revisão do risco expirou."):
                        data_revisao_str = formatar_data_br(data_prox_rev)
                        st.write(f"A data estipulada para a próxima revisão deste risco era **{data_revisao_str}**.")
                        if pode("gr_reavaliacao", "alterar"):
                            st.info("💡 **Recomendação:** Acesse o menu *Gestão de Riscos > Reavaliação do Nível de Risco* para reavaliar as notas e registrar um novo parecer.")

                # 3. ALERTA: AÇÕES DE MITIGAÇÃO ATRASADAS (EXPANDE E MOSTRA AS AÇÕES)
                if acoes_atrasadas_r > 0:
                    tem_alertas = True
                    with st.expander(f"⚠️ **Ações de Mitigação Atrasadas:** Existem {acoes_atrasadas_r} ação(ões) com prazo de conclusão vencido."):
                        if not df_ac_mon.empty:
                            # Filtra apenas as ações atrasadas
                            df_atrasadas = df_ac_mon[
                                df_ac_mon.apply(
                                    lambda r: calcular_situacao_prazo_acao(r.get("status_acao"), r.get("previsao_data_conclusao")) == "⚠️ Atrasada", 
                                    axis=1
                                )
                            ].copy()

                            if not df_atrasadas.empty:
                                df_atrasadas_disp = pd.DataFrame({
                                    "Ação nº": df_atrasadas["numero_sequencial"],
                                    "Descrição da Ação": df_atrasadas["acao"],
                                    "Responsável": df_atrasadas["nome_responsavel_implementacao"],
                                    "Unidade": df_atrasadas["unidade_responsavel"],
                                    "Status": df_atrasadas["status_acao"],
                                    "% Concluído": df_atrasadas["percentual_execucao"].apply(lambda v: f"{int(v or 0)}%"),
                                    "Vencimento Previsto": df_atrasadas["previsao_data_conclusao"].apply(formatar_data_br)
                                })
                                st.dataframe(df_atrasadas_disp, use_container_width=True, hide_index=True)
                            else:
                                st.caption("Nenhuma ação atrasada localizada no detalhamento.")

                # 4. ALERTA: BAIXA EXECUÇÃO DO TRATAMENTO (EXPANDE E MOSTRA TODAS AS AÇÕES E SEUS PROGRESSOS)
                if iet_r < 50.0 and tot_acoes_r > 0:
                    tem_alertas = True
                    with st.expander(f"📉 **Baixa Execução do Tratamento:** O Índice de Execução do Tratamento está em apenas {iet_r}%."):
                        st.caption("Visão detalhada do progresso de todas as ações de tratamento associadas:")
                        if not df_ac_mon.empty:
                            df_progresso_disp = pd.DataFrame({
                                "Ação nº": df_ac_mon["numero_sequencial"],
                                "Descrição da Ação": df_ac_mon["acao"],
                                "Responsável": df_ac_mon["nome_responsavel_implementacao"],
                                "Status": df_ac_mon["status_acao"],
                                "% Executado": df_ac_mon["percentual_execucao"].apply(lambda v: f"{int(v or 0)}%"),
                                "Previsão Conclusão": df_ac_mon["previsao_data_conclusao"].apply(formatar_data_br)
                            })
                            st.dataframe(df_progresso_disp, use_container_width=True, hide_index=True)

                if not tem_alertas:
                    st.success("✅ **Nenhum ponto de atenção crítico detectado.** O acompanhamento do risco está em conformidade com as metas.")

                # ---------------------------------------------------------
                # PLANOS DE AÇÃO (GRUPO RETRÁTIL NO MODELO DOS ALERTAS)
                # ---------------------------------------------------------
                st.divider()
                st.markdown("### 🛡️ Planos de Ação e Progresso das Mitigações")

                # 1. Bloco de Planos de Ação (Modelo Card + Expander)
                if not df_ac_mon.empty:
                    qtd_total_acoes = len(df_ac_mon)
                    
                    # Linha expansível principal (Mesmo padrão visual dos Pontos de Atenção)
                    with st.expander(f"📋 **Todas as Ações de Tratamento:** Existem {qtd_total_acoes} ação(ões) vinculada(s) a este risco.", expanded=False):
                        for _, ac in df_ac_mon.iterrows():
                            seq = ac.get("numero_sequencial", "-")
                            nome_ac = ac.get("acao", "Sem descrição")
                            carater_ac = ac.get("carater_acao", "Preventivo")
                            resp_ac = ac.get("nome_responsavel_implementacao", "Não definido")
                            st_ac = ac.get("status_acao", "Pendente")
                            pct_exec = int(ac.get("percentual_execucao") or ac.get("percentual_conclusao") or 0)
                            dt_fim = formatar_data_br(ac.get("previsao_data_conclusao"))
                            txt_badge, _ = obter_badge_prazo(ac.get("previsao_data_conclusao"), st_ac)

                            # Cards individuais dentro do expander principal
                            with st.container(border=True):
                                col_info, col_status = st.columns([3, 1])
                                
                                with col_info:
                                    st.markdown(f"**Ação #{seq}** | {nome_ac}")
                                    st.caption(f"👤 **Responsável:** {resp_ac} | 📌 **Caráter:** {carater_ac}")
                                
                                with col_status:
                                    st.markdown(f"**Status:** {st_ac}")
                                    st.markdown(f"**Prazo:** {txt_badge}")

                                with st.expander(f"📊 Ver progresso detalhado ({pct_exec}%)"):
                                    st.progress(pct_exec / 100.0, text=f"Concluído: {pct_exec}%")
                                    
                                    col_d1, col_d2 = st.columns(2)
                                    with col_d1:
                                        st.write(f"**Previsão de Conclusão:** {dt_fim}")
                                    with col_d2:
                                        st.write(f"**Situação:** {st_ac}")
                else:
                    st.info("Nenhuma ação de mitigação cadastrada para este risco até o momento.")

                # 2. Linha do Tempo Histórica (Sempre exibida para o risco selecionado)
                with st.expander("🕒 Linha do Tempo Visual e Tramitações Históricas"):
                    renderizar_timeline_risco(r_id)

    # 2. TELA: PAINEL GERAL DE RISCOS
    elif sub_dash == "Painel Geral de Riscos":
        if not pode("dash_geral", "acesso"):
            st.warning("Seu perfil de usuário não possui permissão para acessar o Painel Geral de Riscos.")
        else:
            st.title("📈 Painel Geral de Riscos")
            st.caption("Visão estratégica de governança e monitoramento integrado de exposição a riscos.")

            try:
                res_r = supabase.table("riscos").select("*").execute()
                df_riscos_base = pd.DataFrame(res_r.data or [])
                
                res_a = supabase.table("acoes_tratamento").select("*").execute()
                df_acoes_base = pd.DataFrame(res_a.data or [])

                res_cat_db = supabase.table("categorias_riscos").select("id, tipo, sub_tipo").execute().data or []

                mapa_cat_nomes = {
                    c["id"]: f"{c['tipo']} / {c['sub_tipo']} / {c['detalhamento']}" if c.get('detalhamento') else f"{c['tipo']} / {c['sub_tipo']}" 
                    for c in res_cat_db
                }

            except Exception as e:
                st.error(f"Erro ao carregar dados do banco de dados: {e}")
                df_riscos_base = pd.DataFrame()
                df_acoes_base = pd.DataFrame()
                mapa_cat_nomes = {}

            if not df_riscos_base.empty and "categoria_risco" in df_riscos_base.columns:
                df_riscos_base["nome_categoria"] = df_riscos_base["categoria_risco"].map(mapa_cat_nomes).fillna("Não Categorizado")

            with st.expander("🔍 Filtros Globais do Painel Executivo", expanded=True):
                f_col1, f_col2, f_col3, f_col4, f_col5, f_col6 = st.columns(6)

                with f_col1:
                    opts_unid = ["Todas"] + sorted(list(df_riscos_base["unidade"].dropna().unique())) if not df_riscos_base.empty else ["Todas"]
                    filtro_unid = st.selectbox("🏢 Unidade", opts_unid)

                with f_col2:
                    opts_oe = ["Todos"] + sorted(list(df_riscos_base["objetivo_estrategico"].dropna().unique())) if not df_riscos_base.empty else ["Todos"]
                    filtro_oe = st.selectbox("🎯 Obj. Estratégico", opts_oe)

                with f_col3:
                    opts_cat = ["Todas"] + sorted(list(df_riscos_base["nome_categoria"].dropna().unique())) if not df_riscos_base.empty else ["Todas"]
                    filtro_cat = st.selectbox("🏷️ Categoria", opts_cat)

                with f_col4:
                    opts_nivel = ["Todos", "🔴 Crítico (≥ 15)", "🟡 Médio (8 - 14)", "🟢 Baixo (1 - 7)"]
                    filtro_nivel = st.selectbox("⚡ Nível de Risco", opts_nivel)

                with f_col5:
                    opts_st = ["Todos"] + sorted(list(df_riscos_base["situacao_status"].dropna().unique())) if not df_riscos_base.empty else ["Todos"]
                    filtro_st = st.selectbox("📌 Status Risco", opts_st)

                with f_col6:
                    st.write("")
                    st.write("")
                    if st.button("🧹 Limpar Filtros", use_container_width=True):
                        st.rerun()

                f_dt1, f_dt2 = st.columns(2)
                with f_dt1:
                    dt_inicio_filtro = st.date_input("Data Inicial", value=date(2020, 1, 1), format="DD/MM/YYYY")
                with f_dt2:
                    dt_fim_filtro = st.date_input("Data Final", value=date.today(), format="DD/MM/YYYY")

            df_r_filtrado = df_riscos_base.copy()

            if not df_r_filtrado.empty:
                if filtro_unid != "Todas":
                    df_r_filtrado = df_r_filtrado[df_r_filtrado["unidade"] == filtro_unid]
                if filtro_oe != "Todos":
                    df_r_filtrado = df_r_filtrado[df_r_filtrado["objetivo_estrategico"] == filtro_oe]
                if filtro_cat != "Todas":
                    df_r_filtrado = df_r_filtrado[df_r_filtrado["nome_categoria"] == filtro_cat]
                if filtro_st != "Todos":
                    df_r_filtrado = df_r_filtrado[df_r_filtrado["situacao_status"] == filtro_st]
                
                if filtro_nivel == "🔴 Crítico (≥ 15)":
                    df_r_filtrado = df_r_filtrado[df_r_filtrado["nivel_risco"] >= 15]
                elif filtro_nivel == "🟡 Médio (8 - 14)":
                    df_r_filtrado = df_r_filtrado[(df_r_filtrado["nivel_risco"] >= 8) & (df_r_filtrado["nivel_risco"] < 15)]
                elif filtro_nivel == "🟢 Baixo (1 - 7)":
                    df_r_filtrado = df_r_filtrado[df_r_filtrado["nivel_risco"] < 8]

                if "data_identificacao" in df_r_filtrado.columns:
                    df_r_filtrado["dt_ident_conv"] = pd.to_datetime(df_r_filtrado["data_identificacao"], errors='coerce').dt.date
                    df_r_filtrado = df_r_filtrado[
                        (df_r_filtrado["dt_ident_conv"].isna()) | 
                        ((df_r_filtrado["dt_ident_conv"] >= dt_inicio_filtro) & (df_r_filtrado["dt_ident_conv"] <= dt_fim_filtro))
                    ]

            ids_riscos_filtrados = df_r_filtrado["id"].tolist() if not df_r_filtrado.empty else []
            df_a_filtrado = df_acoes_base[df_acoes_base["risco_id"].isin(ids_riscos_filtrados)].copy() if not df_acoes_base.empty else pd.DataFrame()

            st.divider()

            tot_riscos_f = len(df_r_filtrado)
            criticos_f = sum(1 for _, r in df_r_filtrado.iterrows() if r.get("nivel_risco", 0) >= 15) if not df_r_filtrado.empty else 0
            exposicao_agregada_tot = df_r_filtrado["nivel_risco"].sum() if not df_r_filtrado.empty else 0

            riscos_com_acao = df_a_filtrado["risco_id"].unique() if not df_a_filtrado.empty else []
            riscos_sem_tratamento = sum(1 for r_id in ids_riscos_filtrados if r_id not in riscos_com_acao)

            if not df_a_filtrado.empty:
                total_acoes_f = len(df_a_filtrado)
                acoes_atrasadas_f = sum(
                    1 for _, row in df_a_filtrado.iterrows()
                    if calcular_situacao_prazo_acao(row.get("status_acao"), row.get("previsao_data_conclusao")) == "⚠️ Atrasada"
                )
                pct_acoes_atrasadas = round((acoes_atrasadas_f / total_acoes_f) * 100, 1) if total_acoes_f > 0 else 0.0
            else:
                pct_acoes_atrasadas = 0.0

            kpi_col1, kpi_col2, kpi_col3, kpi_col4, kpi_col5 = st.columns(5)
            kpi_col1.metric("Total de Riscos", tot_riscos_f)
            kpi_col2.metric("Riscos Críticos (≥ 15)", criticos_f, delta_color="inverse")
            kpi_col3.metric(
                "Exposição Agregada (∑ Nível)", 
                exposicao_agregada_tot,
                help="Exposição Agregada (∑ Nível): Representa o somatório total do Nível de Risco (Probabilidade x Impacto) de todos os riscos mapeados dentro do filtro selecionado.\n\nFórmula: ∑ (Probabilidade × Impacto)"
            )
            kpi_col4.metric("Riscos sem Tratamento", riscos_sem_tratamento)
            kpi_col5.metric("% Ações Atrasadas", f"{pct_acoes_atrasadas}%")

            st.divider()

            col_matriz, col_graficos = st.columns([1.2, 1.8])

            with col_matriz:
                st.markdown("### 🎲 Matriz de Riscos 5x5 Consolidada")
                st.caption("Distribuição volumétrica de riscos na matriz institucional.")
                renderizar_matriz_risco_5x5_consolidada(df_r_filtrado)

            with col_graficos:
                st.markdown("### 📊 Distribuição Estratégica dos Riscos")
                
                tab_g_cat, tab_g_oe, tab_g_unid = st.tabs(["🏷️ Por Categoria", "🎯 Por Objetivo Estratégico", "🏢 Por Unidade"])

                with tab_g_cat:
                    if not df_r_filtrado.empty:
                        df_cat_chart = df_r_filtrado["nome_categoria"].value_counts().reset_index()
                        df_cat_chart.columns = ["Categoria", "Quantidade"]
                        st.bar_chart(df_cat_chart.set_index("Categoria"))
                    else:
                        st.info("Sem dados para exibir gráficos.")

                with tab_g_oe:
                    if not df_r_filtrado.empty:
                        df_oe_chart = df_r_filtrado["objetivo_estrategico"].fillna("Não Informado").value_counts().reset_index()
                        df_oe_chart.columns = ["Objetivo Estratégico", "Quantidade"]
                        st.bar_chart(df_oe_chart.set_index("Objetivo Estratégico"))
                    else:
                        st.info("Sem dados para exibir gráficos.")

                with tab_g_unid:
                    if not df_r_filtrado.empty:
                        df_unid_chart = df_r_filtrado["unidade"].value_counts().reset_index()
                        df_unid_chart.columns = ["Unidade", "Quantidade"]
                        st.bar_chart(df_unid_chart.set_index("Unidade"))
                    else:
                        st.info("Sem dados para exibir gráficos.")

            st.divider()

            # ---------------------------------------------------------
            # 1. RANKING DE RISCOS PRIORITÁRIOS
            # ---------------------------------------------------------
            st.markdown("### 🔝 Ranking de Riscos Prioritários")
            st.caption(
                "Ordenado pela Pontuação de Priorização do Risco (IAR).",
                help="💡 **Fórmula do Cálculo de Priorização (IAR):**\n\n"
                     "A pontuação é calculada ponderando:\n"
                     "1. **Nível do Risco (Exposição):** Probabilidade x Impacto [1 a 25].\n"
                     "2. **Ações Atrasadas:** Incremento de peso caso existam pendências vencidas no plano de mitigação.\n"
                     "3. **Revisão Temporal:** Penalização/alerta se a data da próxima revisão do risco estiver pendente ou vencida."
            )

            if not df_r_filtrado.empty:
                top_riscos_lista = []
        
                for _, r_item in df_r_filtrado.iterrows():
                    r_id_f = r_item["id"]
                    n_val = r_item.get("nivel_risco", 1)
            
                    df_ac_r = df_a_filtrado[df_a_filtrado["risco_id"] == r_id_f] if not df_a_filtrado.empty else pd.DataFrame()
                    tot_ac_r = len(df_ac_r)
                    atrasadas_ac_r = sum(
                        1 for _, row in df_ac_r.iterrows()
                        if calcular_situacao_prazo_acao(row.get("status_acao"), row.get("previsao_data_conclusao")) == "⚠️ Atrasada"
                    ) if not df_a_filtrado.empty else 0

                    st_risco_f = r_item.get("situacao_status")
                    sit_rev_r = calcular_situacao_revisao_risco(
                        r_item.get("proxima_revisao"), 
                        status_risco=st_risco_f
                    )

                    iar_dados = calcular_iar_risco(
                        nivel_risco=n_val,
                        acoes_atrasadas=atrasadas_ac_r,
                        total_acoes=tot_ac_r,
                        situacao_revisao=sit_rev_r
                    )

                    iar_valor = iar_dados.get("iar") or iar_dados.get("iar_score") or iar_dados.get("score") or 0.0
                    prioridade_txt = iar_dados.get("classificacao") or iar_dados.get("prioridade") or "Normal"

                    top_riscos_lista.append({
                        "ID": r_id_f,
                        "Risco": r_item.get("evento", "Sem evento"),
                        "Unidade": r_item.get("unidade"),
                        "Nível": n_val,
                        "Ações (Tot/Atr)": f"{tot_ac_r} / {atrasadas_ac_r}",
                        "Situação Revisão": sit_rev_r,
                        "Pontuação de Prioridade": iar_valor,
                        "Prioridade": prioridade_txt,
                        "Status": st_risco_f
                    })

                df_top_final = pd.DataFrame(top_riscos_lista).sort_values(by="Pontuação de Prioridade", ascending=False)
                qtd_top = len(df_top_final)

                # ALTERADO: expanded=False para iniciar a página com o expander fechado
                with st.expander(f"📊 **Tabela do Ranking de Riscos Prioritários:** Exibindo {qtd_top} risco(s) ordenado(s) por priorização", expanded=False):
                    st.dataframe(df_top_final, use_container_width=True, hide_index=True)
            else:
                st.info("Nenhum risco encontrado para exibição no ranking.")

            st.divider()

            # ---------------------------------------------------------
            # 2. ALERTAS INSTITUCIONAIS
            # ---------------------------------------------------------
            st.markdown("### 🚨 Alertas Institucionais")
            st.caption("Monitoramento automatizado de concentrações críticas e alta exposição agregada.")
            
            if not df_r_filtrado.empty:
                df_exp_unidades = calcular_exposicao_agregada(df_r_filtrado, agrupar_por="unidade")
                df_exp_unidades.columns = ["Unidade", "Total Riscos", "Soma Nível Risco", "Média Nível Risco", "Riscos Críticos"]
                
                unidades_criticas = df_exp_unidades[df_exp_unidades["Riscos Críticos"] > 0]
                unidades_alta_exp = df_exp_unidades[df_exp_unidades["Soma Nível Risco"] >= 30]

                tem_alertas_inst = False

                # EXPANDER 1: Concentração de Riscos Críticos (≥ 15)
                if not unidades_criticas.empty:
                    tem_alertas_inst = True
                    tot_unid_crit = len(unidades_criticas)
                    with st.expander(f"🔴 **Concentração de Riscos Críticos:** {tot_unid_crit} unidade(s) apresentam riscos com nível ≥ 15.", expanded=False):
                        for _, u_row in unidades_criticas.iterrows():
                            u_nome = u_row['Unidade']
                            qtd_crit = u_row['Riscos Críticos']
                            
                            # Sub-expander por unidade (2º Nível)
                            with st.expander(f"🔴 **{u_nome}**: Concentra {qtd_crit} risco(s) crítico(s) (Nível ≥ 15)", expanded=False):
                                df_riscos_crit_unid = df_r_filtrado[
                                    (df_r_filtrado["unidade"] == u_nome) & 
                                    (df_r_filtrado["nivel_risco"] >= 15)
                                ]
                                
                                # Seleção de colunas relevantes para exibição rápida
                                colunas_exibir = [c for c in ["id", "evento", "nome_categoria", "nivel_risco", "situacao_status"] if c in df_riscos_crit_unid.columns]
                                st.dataframe(
                                    df_riscos_crit_unid[colunas_exibir].rename(columns={
                                        "id": "ID",
                                        "evento": "Evento de Risco",
                                        "nome_categoria": "Categoria",
                                        "nivel_risco": "Nível",
                                        "situacao_status": "Status"
                                    }),
                                    use_container_width=True,
                                    hide_index=True
                                )

                # EXPANDER 2: Alta Exposição Agregada (≥ 30 pts)
                if not unidades_alta_exp.empty:
                    tem_alertas_inst = True
                    tot_unid_exp = len(unidades_alta_exp)
                    with st.expander(f"⚠️ **Alta Exposição Agregada:** {tot_unid_exp} unidade(s) somam acúmulo igual ou superior a 30 pontos de risco.", expanded=False):
                        for _, u_row in unidades_alta_exp.iterrows():
                            u_nome = u_row['Unidade']
                            soma_exp = u_row['Soma Nível Risco']
                            
                            # Sub-expander por unidade (2º Nível)
                            with st.expander(f"⚠️ **{u_nome}**: Exposição Agregada totalizando ∑ {soma_exp} pontos", expanded=False):
                                df_riscos_exp_unid = df_r_filtrado[df_r_filtrado["unidade"] == u_nome]


                                colunas_exibir = [c for c in ["id", "evento", "nome_categoria", "nivel_risco", "situacao_status"] if c in df_riscos_crit_unid.columns]
                                st.dataframe(
                                    df_riscos_crit_unid[colunas_exibir].rename(columns={
                                        "id": "ID",
                                        "evento": "Evento de Risco",
                                        "nome_categoria": "Categoria",
                                        "nivel_risco": "Nível",
                                        "situacao_status": "Status"
                                    }),
                                    use_container_width=True,
                                    hide_index=True
                                )

                if not tem_alertas_inst:
                    st.success("✅ **Governança Estável**: Nenhuma alta concentração crítica de risco detectada no momento.")
            else:
                st.info("Sem dados suficientes para gerar alertas institucionais.")

# ---------------------------------------------------------
# PÁGINA: BIBLIOTECA
# ---------------------------------------------------------
elif st.session_state.pagina_atual == "Biblioteca":
    if not pode("bib_normativas", "leitura"):
        st.warning("Seu perfil de usuário não possui permissão para acessar a Biblioteca de Documentos.")
    else:
        st.title("📄 Documentos e Normativas")
        st.caption("Acervo de normativas, manuais, diretrizes e documentos institucionais de gestão de riscos.")
        st.divider()
        
        try:
            res_bib = supabase.table("biblioteca").select("*").order("id", desc=True).execute()
            if res_bib.data:
                st.write(f"Total de documentos disponíveis: **{len(res_bib.data)}**")
                for doc in res_bib.data:
                    dt_upload_fmt = formatar_data_hora_br(doc.get('data_upload'))
                    with st.expander(f"📄 {doc['titulo']} (Disponibilizado em {dt_upload_fmt})"):
                        st.write(doc.get('descricao', 'Sem descrição cadastrada.'))
                        st.link_button("📥 Acessar / Baixar PDF", doc['url_publica'])
            else:
                st.info("Nenhum documento disponível no momento.")
        except Exception as e:
            st.error(f"Erro ao carregar a biblioteca: {e}")

# ---------------------------------------------------------
# DEMAIS PÁGINAS / FALLBACK
# ---------------------------------------------------------
else:
    st.title(f"🛠️ {st.session_state.pagina_atual}")
    if st.session_state.sub_pagina_atual:
        st.subheader(f"Área: {st.session_state.sub_pagina_atual}")
    st.info("Você não possui permissão para acessar esta área ou o módulo está em estruturação.")

"""Serviço de Assistente Financeiro Inteligente com Google Gemini e Function Calling.

Fornece análise financeira contextualizada sobre os dados reais do usuário autenticado
(sem nunca expor dados sensíveis como CPF, e-mail, telefone ou hash de senha) e executa
ações reais no banco de dados (lançamentos financeiros, contas fixas, investimentos e metas)
reutilizando integralmente as regras de negócio do sistema.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import os
from typing import Any

from fastapi import HTTPException
import httpx
from pydantic import ValidationError
from sqlalchemy.orm import Session

from esquema import FluxoDinheiroCreate, MetaFinanceiraCreate
from models import ContaBancaria, FluxoDinheiro, MetaFinanceira, Usuario
from rotasdeapi.fluxo_dinheiro import (
    criar_movimentacao,
    sincronizar_movimentacoes_efetivadas,
)
from rotasdeapi.meta_financeira import criar_meta
from rotasdeapi.orcamentos_alertas import ROTULOS_CATEGORIAS_PT


GEMINI_INTERACTIONS_URL = "https://generativelanguage.googleapis.com/v1/interactions"
GEMINI_MODELO_PADRAO = "gemini-4-hydrogen"


def _formatar_brl(valor: Decimal | float | int) -> str:
    quantia = Decimal(str(valor)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    sinal = "-" if quantia < 0 else ""
    inteiro, frac = f"{abs(quantia):.2f}".split(".")
    inteiro_fmt = f"{int(inteiro):,}".replace(",", ".")
    return f"{sinal}R$ {inteiro_fmt},{frac}"


def _converter_decimal(valor: Any) -> Decimal:
    if isinstance(valor, Decimal):
        return valor.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    texto = str(valor).strip().replace("R$", "").replace(" ", "")
    if "," in texto and "." in texto:
        texto = texto.replace(".", "").replace(",", ".")
    elif "," in texto:
        texto = texto.replace(",", ".")
    try:
        return Decimal(texto).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError(f"Valor numérico inválido: {valor}") from exc


def _obter_modelo_gemini() -> str:
    modelo = os.getenv("GEMINI_MODEL", "").strip()
    if not modelo:
        return GEMINI_MODELO_PADRAO
    # Proteção contra modelos legados/depreciados
    if modelo.startswith(("gemini-1.5", "gemini-2.0", "gemini-2.5")):
        return GEMINI_MODELO_PADRAO
    return modelo


def _obter_chave_gemini() -> str:
    return os.getenv("GEMINI_API_KEY", "").strip()


def coletar_contexto_financeiro_seguro(
    db: Session,
    usuario: Usuario,
) -> dict[str, Any]:
    """Coleta apenas dados financeiros do usuário autenticado (zero PII sensível)."""
    sincronizar_movimentacoes_efetivadas(db, usuario.id)

    hoje = date.today()
    inicio_mes = hoje.replace(day=1)

    contas = (
        db.query(ContaBancaria)
        .filter(
            ContaBancaria.usuario_id == usuario.id,
            ContaBancaria.ativa.is_(True),
        )
        .order_by(ContaBancaria.id)
        .all()
    )

    contas_resumo = [
        {
            "id": c.id,
            "nome_banco": c.nome_banco,
            "tipo_conta": c.tipo_conta,
            "saldo_atual": f"{Decimal(str(c.valor_conta_atual)):.2f}",
        }
        for c in contas
    ]
    saldo_total = sum(
        (Decimal(str(c.valor_conta_atual)) for c in contas),
        Decimal("0.00"),
    )

    movs_mes_efetivadas = (
        db.query(FluxoDinheiro)
        .join(ContaBancaria, ContaBancaria.id == FluxoDinheiro.conta_bancaria_id)
        .filter(
            ContaBancaria.usuario_id == usuario.id,
            FluxoDinheiro.efetivada.is_(True),
            FluxoDinheiro.transferencia_id.is_(None),
            FluxoDinheiro.data_movimentacao >= inicio_mes,
            FluxoDinheiro.data_movimentacao <= hoje,
        )
        .all()
    )

    entradas_mes = sum(
        (Decimal(str(m.valor)) for m in movs_mes_efetivadas if m.tipo == "entrada"),
        Decimal("0.00"),
    )
    saidas_mes = sum(
        (Decimal(str(m.valor)) for m in movs_mes_efetivadas if m.tipo == "saida"),
        Decimal("0.00"),
    )
    investimentos_mes = sum(
        (
            Decimal(str(m.valor))
            for m in movs_mes_efetivadas
            if m.tipo == "investimento"
            or (m.tipo == "saida" and m.categoria == "investimento")
        ),
        Decimal("0.00"),
    )

    movs_investimento_total = (
        db.query(FluxoDinheiro)
        .join(ContaBancaria, ContaBancaria.id == FluxoDinheiro.conta_bancaria_id)
        .filter(
            ContaBancaria.usuario_id == usuario.id,
            FluxoDinheiro.efetivada.is_(True),
            FluxoDinheiro.transferencia_id.is_(None),
            (FluxoDinheiro.tipo == "investimento")
            | (FluxoDinheiro.categoria == "investimento"),
        )
        .all()
    )
    total_investido = sum(
        (Decimal(str(m.valor)) for m in movs_investimento_total),
        Decimal("0.00"),
    )
    # Soma também saldo de contas do tipo investimento caso existam
    saldo_contas_investimento = sum(
        (
            Decimal(str(c.valor_conta_atual))
            for c in contas
            if c.tipo_conta == "investimento"
        ),
        Decimal("0.00"),
    )
    if saldo_contas_investimento > total_investido:
        total_investido = saldo_contas_investimento

    metas_ativas_db = (
        db.query(MetaFinanceira)
        .filter(
            MetaFinanceira.usuario_id == usuario.id,
            MetaFinanceira.status == "em_andamento",
        )
        .order_by(MetaFinanceira.id)
        .all()
    )
    metas_resumo = []
    for meta in metas_ativas_db:
        alvo = Decimal(str(meta.valor_meta))
        atual = Decimal(str(meta.valor_atual))
        progresso = round(float((atual / alvo) * 100), 1) if alvo > 0 else 0.0
        metas_resumo.append(
            {
                "id": meta.id,
                "nome": meta.nome,
                "valor_atual": f"{atual:.2f}",
                "valor_meta": f"{alvo:.2f}",
                "progresso_percentual": progresso,
                "data_limite": meta.data_limite.isoformat() if meta.data_limite else None,
            }
        )

    alertas_pendentes_db = (
        db.query(FluxoDinheiro)
        .join(ContaBancaria, ContaBancaria.id == FluxoDinheiro.conta_bancaria_id)
        .filter(
            ContaBancaria.usuario_id == usuario.id,
            FluxoDinheiro.transferencia_id.is_(None),
            FluxoDinheiro.efetivada.is_(False),
        )
        .order_by(FluxoDinheiro.data_movimentacao, FluxoDinheiro.id)
        .limit(20)
        .all()
    )
    alertas_futuros = [
        {
            "id": m.id,
            "tipo": m.tipo,
            "descricao": m.descricao,
            "categoria": m.categoria,
            "valor": f"{Decimal(str(m.valor)):.2f}",
            "data_movimentacao": m.data_movimentacao.isoformat(),
            "natureza_conta": m.natureza_conta,
            "dia_repeticao": m.dia_repeticao,
        }
        for m in alertas_pendentes_db
    ]

    primeiro_nome = (usuario.nome_completo or "Titular").strip().split()[0]

    return {
        "primeiro_nome": primeiro_nome,
        "data_atual": hoje.isoformat(),
        "contas_bancarias": contas_resumo,
        "saldo_total": f"{saldo_total:.2f}",
        "resumo_mes_atual": {
            "mes": hoje.strftime("%Y-%m"),
            "entradas": f"{entradas_mes:.2f}",
            "saidas": f"{saidas_mes:.2f}",
            "investimentos": f"{investimentos_mes:.2f}",
            "resultado": f"{(entradas_mes - saidas_mes):.2f}",
        },
        "total_investido": f"{total_investido:.2f}",
        "metas_ativas": metas_resumo,
        "alertas_futuros": alertas_futuros,
    }


def _definicao_ferramentas_gemini() -> list[dict[str, Any]]:
    """Retorna a especificação JSON Schema das ferramentas para a Interactions API."""
    return [
        {
            "type": "function",
            "name": "registrar_movimentacao",
            "description": (
                "Registra uma movimentação financeira real para o usuário autenticado "
                "(entrada, saída, investimento, transferência entre contas ou transferência externa). "
                "Suporta contas fixas e ganhos fixos com dia de repetição mensal, além de agendamentos futuros."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "tipo": {
                        "type": "string",
                        "enum": [
                            "entrada",
                            "saida",
                            "investimento",
                            "transferencia",
                            "transferencia_externa",
                        ],
                        "description": "Tipo da movimentação financeira.",
                    },
                    "valor": {
                        "type": "number",
                        "description": "Valor positivo em reais (ex: 85.50).",
                    },
                    "descricao": {
                        "type": "string",
                        "description": "Descrição clara da movimentação (ex: 'Supermercado', 'Internet residencial', 'Salário mensal').",
                    },
                    "categoria": {
                        "type": "string",
                        "enum": [
                            "alimentacao",
                            "compras",
                            "contas",
                            "educacao",
                            "freelance",
                            "impostos",
                            "investimento",
                            "lazer",
                            "moradia",
                            "outros",
                            "salario",
                            "saude",
                            "transporte",
                            "vendas",
                        ],
                        "description": "Categoria da movimentação.",
                    },
                    "natureza_conta": {
                        "type": "string",
                        "enum": ["fixa", "variavel"],
                        "description": "Use 'fixa' para contas fixas mensais ou salários/ganhos fixos; 'variavel' para gastos ou ganhos avulsos.",
                    },
                    "dia_repeticao": {
                        "type": "integer",
                        "description": "Dia do mês (1 a 31) para repetição mensal quando natureza_conta for 'fixa'.",
                    },
                    "tipo_investimento": {
                        "type": "string",
                        "enum": [
                            "Poupança",
                            "CDB",
                            "LCI / LCA",
                            "Tesouro Direto",
                            "Fundos de Investimento",
                            "Ação",
                            "Fundos de Índice (ETFs)",
                            "Fundos Imobiliários (FIIs)",
                            "Subscrição",
                        ],
                        "description": "Obrigatório quando tipo for 'investimento'.",
                    },
                    "data_movimentacao": {
                        "type": "string",
                        "description": "Data no formato YYYY-MM-DD. Se omitida em conta fixa com dia_repeticao, o sistema calcula automaticamente pela regra temporal.",
                    },
                    "conta_bancaria_id": {
                        "type": "integer",
                        "description": "ID da conta bancária de origem/movimentação. Omita para usar a conta principal ativa.",
                    },
                    "nome_conta": {
                        "type": "string",
                        "description": "Nome do banco citado pelo usuário caso não informe o ID.",
                    },
                    "conta_destino_id": {
                        "type": "integer",
                        "description": "ID da conta de destino (apenas quando tipo for 'transferencia').",
                    },
                    "nome_conta_destino": {
                        "type": "string",
                        "description": "Nome do banco de destino (apenas quando tipo for 'transferencia').",
                    },
                    "observacao": {
                        "type": "string",
                        "description": "Observação opcional sobre o lançamento.",
                    },
                },
                "required": ["tipo", "valor"],
            },
        },
        {
            "type": "function",
            "name": "criar_meta_financeira",
            "description": "Cria uma nova meta financeira de economia ou objetivo patrimonial para o usuário autenticado.",
            "parameters": {
                "type": "object",
                "properties": {
                    "nome": {
                        "type": "string",
                        "description": "Título da meta (ex: 'Reserva de Emergência', 'Viagem 2027').",
                    },
                    "valor_meta": {
                        "type": "number",
                        "description": "Valor alvo da meta em reais (maior que zero).",
                    },
                    "valor_atual": {
                        "type": "number",
                        "description": "Valor já acumulado até o momento (padrão 0).",
                    },
                    "data_limite": {
                        "type": "string",
                        "description": "Prazo desejado no formato YYYY-MM-DD (opcional).",
                    },
                    "descricao": {
                        "type": "string",
                        "description": "Descrição opcional da meta.",
                    },
                },
                "required": ["nome", "valor_meta"],
            },
        },
    ]


def _construir_system_instruction(contexto: dict[str, Any]) -> str:
    return (
        "Você é o Assistente Financeiro do sistema Fluxo de Caixa.\n"
        "Regras obrigatórias de comunicação e segurança:\n"
        "1. Responda sempre em Português do Brasil (PT-BR), de forma clara, objetiva, educada e profissional.\n"
        "2. Nunca utilize emojis nas respostas.\n"
        "3. Nunca solicite nem mencione CPF, senhas, e-mail, telefone ou tokens.\n"
        "4. Baseie suas análises estritamente nos dados financeiros reais fornecidos no contexto abaixo.\n"
        "5. Quando o usuário pedir para registrar uma entrada, saída, gasto, ganho, conta fixa, salário fixo, "
        "investimento, transferência ou agendamento futuro, chame a ferramenta `registrar_movimentacao`.\n"
        "6. Quando o usuário pedir para criar uma meta financeira, chame a ferramenta `criar_meta_financeira`.\n"
        "7. Se o usuário não especificar qual conta bancária utilizar, omita `conta_bancaria_id` para que o sistema "
        "utilize automaticamente a conta principal ativa do usuário.\n"
        "8. Para contas fixas ou ganhos fixos com um dia do mês informado (ex: 'dia 15'), passe "
        "`natureza_conta='fixa'` e `dia_repeticao=<dia>`, sem forçar uma data manual (deixe o sistema aplicar "
        "a regra temporal: se o dia já passou no mês, agenda para o próximo mês mantendo o saldo atual intacto).\n"
        "9. Sempre que uma ferramenta for executada com sucesso, confirme explicitamente os detalhes registrados "
        "(tipo, descrição, valor formatado em reais, conta bancária, data e se foi efetivada no saldo ou agendada em Alertas).\n\n"
        f"Contexto financeiro real do usuário (data de hoje: {contexto['data_atual']}):\n"
        f"{json.dumps(contexto, ensure_ascii=False, indent=2)}"
    )


def _selecionar_conta_usuario(
    db: Session,
    usuario_id: int,
    conta_id: int | None = None,
    nome_conta: str | None = None,
) -> ContaBancaria | None:
    contas_ativas = (
        db.query(ContaBancaria)
        .filter(
            ContaBancaria.usuario_id == usuario_id,
            ContaBancaria.ativa.is_(True),
        )
        .order_by(ContaBancaria.id)
        .all()
    )
    if not contas_ativas:
        return None

    if conta_id is not None:
        for conta in contas_ativas:
            if conta.id == int(conta_id):
                return conta

    if nome_conta:
        termo = nome_conta.strip().casefold()
        for conta in contas_ativas:
            if termo in conta.nome_banco.casefold():
                return conta

    # Prioriza a primeira conta corrente ativa, caso contrário a primeira ativa
    for conta in contas_ativas:
        if conta.tipo_conta == "corrente":
            return conta
    return contas_ativas[0]


def _normalizar_argumentos_movimentacao(args: dict[str, Any]) -> dict[str, Any]:
    tipo_bruto = str(args.get("tipo") or "").strip().casefold()
    natureza_bruta = str(args.get("natureza_conta") or "").strip().casefold()

    mapa_tipo = {
        "entrada": "entrada",
        "receita": "entrada",
        "ganho": "entrada",
        "ganho_fixo": "entrada",
        "ganho_variavel": "entrada",
        "saida": "saida",
        "saída": "saida",
        "despesa": "saida",
        "gasto": "saida",
        "conta_fixa": "saida",
        "conta_variavel": "saida",
        "investimento": "investimento",
        "aporte": "investimento",
        "transferencia": "transferencia",
        "transferência": "transferencia",
        "transferencia_externa": "transferencia_externa",
    }
    tipo = mapa_tipo.get(tipo_bruto, tipo_bruto)

    natureza: str | None = None
    if tipo_bruto in ("ganho_fixo", "conta_fixa") or natureza_bruta in (
        "fixa",
        "fixo",
        "conta_fixa",
        "ganho_fixo",
    ):
        natureza = "fixa"
    elif tipo_bruto in ("ganho_variavel", "conta_variavel") or natureza_bruta in (
        "variavel",
        "variável",
        "conta_variavel",
        "ganho_variavel",
    ):
        natureza = "variavel"

    dia_repeticao = args.get("dia_repeticao")
    if dia_repeticao is not None and str(dia_repeticao).strip() != "":
        dia_repeticao = int(dia_repeticao)
        if natureza is None:
            natureza = "fixa"
    else:
        dia_repeticao = None

    data_str = args.get("data_movimentacao")
    data_mov = date.today()
    if data_str and str(data_str).strip():
        data_mov = date.fromisoformat(str(data_str).strip()[:10])

    return {
        "tipo": tipo,
        "valor": _converter_decimal(args.get("valor")),
        "descricao": args.get("descricao"),
        "categoria": args.get("categoria"),
        "natureza_conta": natureza,
        "dia_repeticao": dia_repeticao,
        "tipo_investimento": args.get("tipo_investimento"),
        "data_movimentacao": data_mov,
        "observacao": args.get("observacao"),
        "conta_bancaria_id": args.get("conta_bancaria_id"),
        "nome_conta": args.get("nome_conta"),
        "conta_destino_id": args.get("conta_destino_id"),
        "nome_conta_destino": args.get("nome_conta_destino"),
    }


def _executar_ferramenta(
    nome: str,
    argumentos: dict[str, Any],
    db: Session,
    usuario: Usuario,
) -> tuple[dict[str, Any], bool]:
    """Executa a ferramenta solicitada pela IA reutilizando as rotas oficiais do sistema."""
    try:
        if nome == "registrar_movimentacao":
            norm = _normalizar_argumentos_movimentacao(argumentos)
            conta = _selecionar_conta_usuario(
                db,
                usuario.id,
                conta_id=norm["conta_bancaria_id"],
                nome_conta=norm["nome_conta"],
            )
            if not conta:
                return (
                    {
                        "sucesso": False,
                        "erro": "Você ainda não possui nenhuma conta bancária ativa. Cadastre uma conta bancária na aba Contas antes de registrar movimentações.",
                    },
                    False,
                )

            conta_destino_id = None
            if norm["tipo"] == "transferencia":
                conta_destino = _selecionar_conta_usuario(
                    db,
                    usuario.id,
                    conta_id=norm["conta_destino_id"],
                    nome_conta=norm["nome_conta_destino"],
                )
                if not conta_destino or conta_destino.id == conta.id:
                    return (
                        {
                            "sucesso": False,
                            "erro": "Informe uma conta bancária de destino diferente da conta de origem para realizar a transferência.",
                        },
                        False,
                    )
                conta_destino_id = conta_destino.id

            payload = FluxoDinheiroCreate(
                conta_bancaria_id=conta.id,
                conta_destino_id=conta_destino_id,
                descricao=norm["descricao"],
                valor=norm["valor"],
                tipo=norm["tipo"],
                categoria=norm["categoria"],
                data_movimentacao=norm["data_movimentacao"],
                observacao=norm["observacao"],
                natureza_conta=norm["natureza_conta"],
                dia_repeticao=norm["dia_repeticao"],
                tipo_investimento=norm["tipo_investimento"],
            )
            mov = criar_movimentacao(dados=payload, db=db, usuario_logado=usuario)
            db.refresh(conta)

            return (
                {
                    "sucesso": True,
                    "acao": "registrar_movimentacao",
                    "movimentacao_id": mov.id,
                    "tipo": mov.tipo,
                    "descricao": mov.descricao,
                    "categoria": ROTULOS_CATEGORIAS_PT.get(mov.categoria, mov.categoria),
                    "valor": _formatar_brl(mov.valor),
                    "conta_bancaria": conta.nome_banco,
                    "novo_saldo_conta": _formatar_brl(conta.valor_conta_atual),
                    "data_movimentacao": mov.data_movimentacao.strftime("%d/%m/%Y"),
                    "efetivada": bool(mov.efetivada),
                    "status_saldo": (
                        "Efetivada imediatamente no saldo da conta."
                        if mov.efetivada
                        else "Agendada para data futura: o saldo atual da conta foi mantido intacto e o lançamento aparece em Alertas e Notificações."
                    ),
                },
                True,
            )

        if nome == "criar_meta_financeira":
            nome_meta = str(argumentos.get("nome") or "").strip()
            valor_meta = _converter_decimal(argumentos.get("valor_meta"))
            valor_atual = (
                _converter_decimal(argumentos.get("valor_atual"))
                if argumentos.get("valor_atual") is not None
                else Decimal("0.00")
            )
            data_limite_raw = argumentos.get("data_limite")
            data_limite = (
                date.fromisoformat(str(data_limite_raw).strip()[:10])
                if data_limite_raw and str(data_limite_raw).strip()
                else None
            )
            payload_meta = MetaFinanceiraCreate(
                nome=nome_meta,
                valor_meta=valor_meta,
                valor_atual=valor_atual,
                data_inicio=date.today(),
                data_limite=data_limite,
                descricao=argumentos.get("descricao"),
            )
            meta = criar_meta(dados=payload_meta, db=db, usuario_logado=usuario)
            return (
                {
                    "sucesso": True,
                    "acao": "criar_meta_financeira",
                    "meta_id": meta.id,
                    "nome": meta.nome,
                    "valor_meta": _formatar_brl(meta.valor_meta),
                    "valor_atual": _formatar_brl(meta.valor_atual),
                    "data_limite": (
                        meta.data_limite.strftime("%d/%m/%Y")
                        if meta.data_limite
                        else "Sem prazo definido"
                    ),
                },
                True,
            )

        return ({"sucesso": False, "erro": f"Ferramenta desconhecida: {nome}"}, False)

    except HTTPException as exc:
        db.rollback()
        return ({"sucesso": False, "erro": str(exc.detail)}, False)
    except (ValidationError, ValueError) as exc:
        db.rollback()
        if isinstance(exc, ValidationError) and exc.errors():
            msg = str(exc.errors()[0].get("msg", "Dados inválidos para a operação."))
            msg = msg.replace("Value error, ", "")
        else:
            msg = str(exc)
        return ({"sucesso": False, "erro": msg}, False)


def _chamar_gemini_interactions(
    api_key: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Executa uma chamada REST à Gemini Interactions API (v1)."""
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }
    with httpx.Client(timeout=30.0) as client:
        resposta = client.post(
            GEMINI_INTERACTIONS_URL,
            headers=headers,
            json=payload,
        )
        resposta.raise_for_status()
        return resposta.json()


def _extrair_texto_interacao(dados_resposta: dict[str, Any]) -> str:
    """Extrai o texto final de resposta da Interactions API (steps ou output_text)."""
    steps = dados_resposta.get("steps")
    if isinstance(steps, list):
        partes_texto: list[str] = []
        for step in steps:
            if not isinstance(step, dict):
                continue
            if step.get("type") == "model_output":
                for bloco in step.get("content") or []:
                    if isinstance(bloco, dict) and bloco.get("type") == "text":
                        texto = str(bloco.get("text") or "").strip()
                        if texto:
                            partes_texto.append(texto)
        if partes_texto:
            return "\n\n".join(partes_texto)

    output_text = dados_resposta.get("output_text")
    if isinstance(output_text, str) and output_text.strip():
        return output_text.strip()

    return ""


def _extrair_function_calls(dados_resposta: dict[str, Any]) -> list[dict[str, Any]]:
    steps = dados_resposta.get("steps")
    if not isinstance(steps, list):
        return []
    chamadas = []
    for step in steps:
        if isinstance(step, dict) and step.get("type") == "function_call":
            chamadas.append(step)
    return chamadas


def _formatar_confirmacao_local_acoes(resultados_acoes: list[dict[str, Any]]) -> str:
    linhas: list[str] = []
    for res in resultados_acoes:
        if not res.get("sucesso"):
            linhas.append(f"Não foi possível concluir a ação: {res.get('erro', 'erro desconhecido')}.")
            continue
        if res.get("acao") == "registrar_movimentacao":
            linhas.append(
                f"Movimentação registrada com sucesso: {res['descricao']} ({res['tipo']}), "
                f"valor {res['valor']}, na conta {res['conta_bancaria']}, para {res['data_movimentacao']}. "
                f"{res['status_saldo']}"
            )
        elif res.get("acao") == "criar_meta_financeira":
            linhas.append(
                f"Meta financeira criada com sucesso: {res['nome']}, objetivo de {res['valor_meta']} "
                f"(prazo: {res['data_limite']})."
            )
    return "\n".join(linhas) if linhas else "Operação concluída com sucesso."


def _montar_input_com_historico(
    mensagem: str,
    historico: list[dict[str, str]] | None,
) -> str:
    blocos: list[str] = []
    if historico:
        for item in historico[-10:]:
            if not isinstance(item, dict):
                continue
            papel_raw = str(item.get("role") or item.get("papel") or "").strip().lower()
            conteudo = str(item.get("content") or item.get("conteudo") or "").strip()
            if not conteudo:
                continue
            rotulo = "Usuário" if papel_raw in ("user", "usuario", "usuário") else "Assistente"
            blocos.append(f"{rotulo}: {conteudo}")
    if blocos:
        historico_texto = "\n".join(blocos)
        return f"Histórico recente da conversa:\n{historico_texto}\n\nMensagem atual do usuário:\n{mensagem}"
    return mensagem


def _gerar_diagnostico_contingencia(
    mensagem: str,
    contexto: dict[str, Any],
) -> str:
    """Resposta local inteligente quando GEMINI_API_KEY não está configurada ou indisponível."""
    texto_lower = mensagem.strip().casefold()
    nome = contexto["primeiro_nome"]
    saldo_total = _formatar_brl(Decimal(contexto["saldo_total"]))
    entradas = _formatar_brl(Decimal(contexto["resumo_mes_atual"]["entradas"]))
    saidas = _formatar_brl(Decimal(contexto["resumo_mes_atual"]["saidas"]))
    resultado = _formatar_brl(Decimal(contexto["resumo_mes_atual"]["resultado"]))
    investido = _formatar_brl(Decimal(contexto["total_investido"]))

    contas = contexto["contas_bancarias"]
    metas = contexto["metas_ativas"]
    alertas = contexto["alertas_futuros"]

    partes: list[str] = [f"Olá, {nome}. Aqui está o diagnóstico atualizado da sua saúde financeira:"]

    if contas:
        lista_contas = ", ".join(
            f"{c['nome_banco']} ({_formatar_brl(Decimal(c['saldo_atual']))})"
            for c in contas
        )
        partes.append(f"Saldo total consolidado: {saldo_total} ({lista_contas}).")
    else:
        partes.append("Você ainda não possui contas bancárias ativas cadastradas.")

    partes.append(
        f"Resumo do mês atual: Entradas de {entradas}, Saídas de {saidas} "
        f"(resultado mensal de {resultado}) e Total Investido de {investido}."
    )

    if alertas:
        resumo_alertas = "; ".join(
            f"{a['descricao']} ({_formatar_brl(Decimal(a['valor']))} em {date.fromisoformat(a['data_movimentacao']).strftime('%d/%m/%Y')})"
            for a in alertas[:5]
        )
        partes.append(f"Alertas futuros agendados ({len(alertas)}): {resumo_alertas}.")
    else:
        partes.append("Alertas futuros: nenhum lançamento agendado pendente no momento.")

    if metas:
        resumo_metas = "; ".join(
            f"{m['nome']} ({m['progresso_percentual']}% de {_formatar_brl(Decimal(m['valor_meta']))})"
            for m in metas[:3]
        )
        partes.append(f"Metas em andamento ({len(metas)}): {resumo_metas}.")

    if any(
        termo in texto_lower
        for termo in ("gastei", "investir", "agendar", "criar meta", "registrar", "paguei", "recebi")
    ):
        partes.append(
            "Nota: no momento o assistente está em modo de contingência local (sem chave GEMINI_API_KEY ativa). "
            "Para executar lançamentos automáticos por texto, configure a variável GEMINI_API_KEY no servidor "
            "ou utilize o botão 'Nova movimentação' no topo do painel."
        )

    return "\n\n".join(partes)


def processar_mensagem_assistente(
    mensagem: str,
    historico: list[dict[str, str]] | None,
    db: Session,
    usuario: Usuario,
) -> dict[str, Any]:
    """Processa uma mensagem do chat com Gemini (Function Calling) ou contingência local."""
    contexto = coletar_contexto_financeiro_seguro(db, usuario)
    api_key = _obter_chave_gemini()

    if not api_key:
        return {
            "resposta": _gerar_diagnostico_contingencia(mensagem, contexto),
            "acao_executada": False,
            "dados_atualizados": False,
        }

    modelo = _obter_modelo_gemini()
    system_instruction = _construir_system_instruction(contexto)
    tools = _definicao_ferramentas_gemini()
    entrada_usuario = _montar_input_com_historico(mensagem, historico)

    acao_executada = False
    dados_atualizados = False
    resultados_acumulados: list[dict[str, Any]] = []

    try:
        payload_inicial: dict[str, Any] = {
            "model": modelo,
            "system_instruction": system_instruction,
            "tools": tools,
            "input": entrada_usuario,
        }
        resposta_api = _chamar_gemini_interactions(api_key, payload_inicial)

        # Loop controlado de Function Calling (até 3 rodadas)
        for _ in range(3):
            chamadas = _extrair_function_calls(resposta_api)
            if not chamadas:
                break

            function_results_steps: list[dict[str, Any]] = []
            for fc in chamadas:
                nome_tool = str(fc.get("name") or "")
                call_id = str(fc.get("id") or "")
                argumentos = fc.get("arguments")
                if not isinstance(argumentos, dict):
                    argumentos = {}

                resultado_tool, modificou_banco = _executar_ferramenta(
                    nome=nome_tool,
                    argumentos=argumentos,
                    db=db,
                    usuario=usuario,
                )
                resultados_acumulados.append(resultado_tool)
                if resultado_tool.get("sucesso"):
                    acao_executada = True
                if modificou_banco:
                    dados_atualizados = True

                function_results_steps.append(
                    {
                        "type": "function_result",
                        "call_id": call_id,
                        "name": nome_tool,
                        "result": json.dumps(resultado_tool, ensure_ascii=False),
                        "is_error": not bool(resultado_tool.get("sucesso")),
                    }
                )

            interaction_id = resposta_api.get("id")
            if not interaction_id:
                break

            payload_continuacao: dict[str, Any] = {
                "model": modelo,
                "previous_interaction_id": interaction_id,
                "system_instruction": system_instruction,
                "tools": tools,
                "input": function_results_steps,
            }
            resposta_api = _chamar_gemini_interactions(api_key, payload_continuacao)

        texto_final = _extrair_texto_interacao(resposta_api)
        if not texto_final and resultados_acumulados:
            texto_final = _formatar_confirmacao_local_acoes(resultados_acumulados)
        if not texto_final:
            texto_final = _gerar_diagnostico_contingencia(mensagem, contexto)

        return {
            "resposta": texto_final,
            "acao_executada": acao_executada,
            "dados_atualizados": dados_atualizados,
        }

    except (httpx.HTTPError, ValueError, KeyError):
        if resultados_acumulados:
            return {
                "resposta": _formatar_confirmacao_local_acoes(resultados_acumulados),
                "acao_executada": acao_executada,
                "dados_atualizados": dados_atualizados,
            }
        return {
            "resposta": _gerar_diagnostico_contingencia(mensagem, contexto),
            "acao_executada": False,
            "dados_atualizados": False,
        }

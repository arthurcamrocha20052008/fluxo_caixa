from datetime import date, timedelta
from decimal import Decimal
import json
from pathlib import Path
from random import randint
from uuid import uuid4

from fastapi.testclient import TestClient

import servicos.assistente_ia as assistente_service


def _cpf_valido() -> str:
    corpo = [randint(0, 9) for _ in range(9)]
    d1 = sum(a * b for a, b in zip(corpo, range(10, 1, -1))) % 11
    corpo.append(0 if d1 < 2 else 11 - d1)
    d2 = sum(a * b for a, b in zip(corpo, range(11, 1, -1))) % 11
    corpo.append(0 if d2 < 2 else 11 - d2)
    return "".join(map(str, corpo))


def _criar_usuario_e_conta(
    client: TestClient,
    saldo_inicial: str = "2000.00",
) -> tuple[dict, dict, dict]:
    cpf = _cpf_valido()
    email = f"assistente-{uuid4().hex[:10]}@example.com"
    senha = "SenhaForte2026!"

    cad = client.post(
        "/usuarios/",
        json={
            "nome_completo": "Marina Silva",
            "cpf": cpf,
            "email": email,
            "senha": senha,
        },
    )
    assert cad.status_code == 201, cad.text

    login = client.post(
        "/login",
        data={"username": email, "password": senha},
    )
    assert login.status_code == 200, login.text
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    conta = client.post(
        "/contas-bancarias/",
        headers=headers,
        json={
            "nome_banco": "Banco Principal",
            "tipo_conta": "corrente",
            "valor_conta_atual": saldo_inicial,
            "ativa": True,
        },
    )
    assert conta.status_code == 201, conta.text
    return {"cpf": cpf, "email": email, "senha": senha}, headers, conta.json()


def test_assistente_chat_exige_autenticacao(client: TestClient) -> None:
    resposta = client.post(
        "/assistente/chat",
        json={"mensagem": "Como está meu saldo?", "historico": []},
    )
    assert resposta.status_code == 401


def test_assistente_pergunta_consultiva_usa_dados_reais_e_nao_vaza_cpf(
    client: TestClient,
    monkeypatch,
) -> None:
    dados_user, headers, _ = _criar_usuario_e_conta(client, saldo_inicial="3450.75")
    monkeypatch.setenv("GEMINI_API_KEY", "chave-teste-mock")

    payloads_enviados: list[dict] = []

    def _mock_gemini(api_key: str, payload: dict) -> dict:
        payloads_enviados.append(payload)
        return {
            "id": "int_consulta_1",
            "status": "completed",
            "steps": [
                {
                    "type": "model_output",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "Seu saldo total consolidado é de R$ 3.450,75 na conta Banco Principal, "
                                "sem alertas futuros pendentes no momento."
                            ),
                        }
                    ],
                }
            ],
        }

    monkeypatch.setattr(assistente_service, "_chamar_gemini_interactions", _mock_gemini)

    resp = client.post(
        "/assistente/chat",
        headers=headers,
        json={
            "mensagem": "Como está meu saldo e meus alertas?",
            "historico": [],
        },
    )
    assert resp.status_code == 200, resp.text
    corpo = resp.json()
    assert corpo["acao_executada"] is False
    assert corpo["dados_atualizados"] is False
    assert "3.450,75" in corpo["resposta"]

    # Garante privacidade estrita: nenhum dado sensível enviado à IA nem exposto
    assert len(payloads_enviados) == 1
    payload_serializado = json.dumps(payloads_enviados[0], ensure_ascii=False)
    assert "3450.75" in payload_serializado
    assert "Banco Principal" in payload_serializado
    assert dados_user["cpf"] not in payload_serializado
    assert dados_user["email"] not in payload_serializado
    assert dados_user["senha"] not in payload_serializado
    assert dados_user["cpf"] not in corpo["resposta"]


def test_assistente_registra_gasto_hoje_via_function_calling(
    client: TestClient,
    monkeypatch,
) -> None:
    _, headers, conta = _criar_usuario_e_conta(client, saldo_inicial="1000.00")
    monkeypatch.setenv("GEMINI_API_KEY", "chave-teste-mock")

    chamadas = {"n": 0}

    def _mock_gemini(api_key: str, payload: dict) -> dict:
        chamadas["n"] += 1
        if chamadas["n"] == 1:
            return {
                "id": "int_gasto_1",
                "status": "requires_action",
                "steps": [
                    {
                        "type": "function_call",
                        "id": "fc_gasto_1",
                        "name": "registrar_movimentacao",
                        "arguments": {
                            "tipo": "saida",
                            "valor": 85.0,
                            "descricao": "Supermercado",
                            "categoria": "alimentacao",
                            "natureza_conta": "variavel",
                        },
                    }
                ],
            }
        return {
            "id": "int_gasto_2",
            "status": "completed",
            "steps": [
                {
                    "type": "model_output",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "Gasto registrado com sucesso: Supermercado no valor de R$ 85,00 "
                                "na conta Banco Principal. Novo saldo: R$ 915,00."
                            ),
                        }
                    ],
                }
            ],
        }

    monkeypatch.setattr(assistente_service, "_chamar_gemini_interactions", _mock_gemini)

    resp = client.post(
        "/assistente/chat",
        headers=headers,
        json={"mensagem": "Gastei R$ 85 no mercado hoje", "historico": []},
    )
    assert resp.status_code == 200, resp.text
    corpo = resp.json()
    assert corpo["acao_executada"] is True
    assert corpo["dados_atualizados"] is True
    assert "85,00" in corpo["resposta"]

    # Verifica que o saldo foi debitado no banco de dados
    conta_atualizada = client.get(f"/contas-bancarias/{conta['id']}", headers=headers).json()
    assert Decimal(conta_atualizada["valor_conta_atual"]) == Decimal("915.00")

    movs = client.get("/fluxo-dinheiro/", headers=headers).json()
    assert len(movs) == 1
    assert movs[0]["descricao"] == "Supermercado"
    assert movs[0]["categoria"] == "alimentacao"
    assert movs[0]["efetivada"] is True


def test_assistente_agenda_conta_futura_preserva_saldo_e_gera_alerta(
    client: TestClient,
    monkeypatch,
) -> None:
    _, headers, conta = _criar_usuario_e_conta(client, saldo_inicial="1500.00")
    monkeypatch.setenv("GEMINI_API_KEY", "chave-teste-mock")
    data_futura = date.today() + timedelta(days=12)

    chamadas = {"n": 0}

    def _mock_gemini(api_key: str, payload: dict) -> dict:
        chamadas["n"] += 1
        if chamadas["n"] == 1:
            return {
                "id": "int_futuro_1",
                "status": "requires_action",
                "steps": [
                    {
                        "type": "function_call",
                        "id": "fc_futuro_1",
                        "name": "registrar_movimentacao",
                        "arguments": {
                            "tipo": "saida",
                            "valor": 120.0,
                            "descricao": "Internet residencial",
                            "categoria": "contas",
                            "natureza_conta": "fixa",
                            "dia_repeticao": data_futura.day,
                            "data_movimentacao": data_futura.isoformat(),
                        },
                    }
                ],
            }
        return {
            "id": "int_futuro_2",
            "status": "completed",
            "steps": [
                {
                    "type": "model_output",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                f"Conta fixa agendada: Internet residencial no valor de R$ 120,00 "
                                f"para {data_futura.strftime('%d/%m/%Y')}. Seu saldo atual foi mantido intacto."
                            ),
                        }
                    ],
                }
            ],
        }

    monkeypatch.setattr(assistente_service, "_chamar_gemini_interactions", _mock_gemini)

    resp = client.post(
        "/assistente/chat",
        headers=headers,
        json={"mensagem": "Agendar conta fixa de internet R$ 120", "historico": []},
    )
    assert resp.status_code == 200, resp.text
    corpo = resp.json()
    assert corpo["acao_executada"] is True
    assert corpo["dados_atualizados"] is True

    # Regra de negócio preservada: saldo permanece intacto
    conta_atualizada = client.get(f"/contas-bancarias/{conta['id']}", headers=headers).json()
    assert Decimal(conta_atualizada["valor_conta_atual"]) == Decimal("1500.00")

    # Aparece em Alertas e Notificações
    alertas = client.get("/alertas", headers=headers).json()
    assert any("Internet residencial" in a["mensagem"] for a in alertas)


def test_assistente_registra_investimento_e_cria_meta_via_function_calling(
    client: TestClient,
    monkeypatch,
) -> None:
    _, headers, conta = _criar_usuario_e_conta(client, saldo_inicial="2000.00")
    monkeypatch.setenv("GEMINI_API_KEY", "chave-teste-mock")

    chamadas = {"n": 0}

    def _mock_gemini(api_key: str, payload: dict) -> dict:
        chamadas["n"] += 1
        if chamadas["n"] == 1:
            return {
                "id": "int_inv_1",
                "status": "requires_action",
                "steps": [
                    {
                        "type": "function_call",
                        "id": "fc_inv_1",
                        "name": "registrar_movimentacao",
                        "arguments": {
                            "tipo": "investimento",
                            "valor": 500.0,
                            "tipo_investimento": "CDB",
                            "descricao": "Aporte CDB Liquidez Diária",
                        },
                    },
                    {
                        "type": "function_call",
                        "id": "fc_meta_1",
                        "name": "criar_meta_financeira",
                        "arguments": {
                            "nome": "Reserva de Emergência",
                            "valor_meta": 10000.0,
                            "valor_atual": 500.0,
                            "data_limite": (date.today() + timedelta(days=365)).isoformat(),
                        },
                    },
                ],
            }
        return {
            "id": "int_inv_2",
            "status": "completed",
            "steps": [
                {
                    "type": "model_output",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "Investimento de R$ 500,00 em CDB registrado e meta Reserva de Emergência "
                                "(alvo de R$ 10.000,00) criada com sucesso."
                            ),
                        }
                    ],
                }
            ],
        }

    monkeypatch.setattr(assistente_service, "_chamar_gemini_interactions", _mock_gemini)

    resp = client.post(
        "/assistente/chat",
        headers=headers,
        json={
            "mensagem": "Investir R$ 500 em CDB e criar meta Reserva de Emergência de R$ 10.000",
            "historico": [],
        },
    )
    assert resp.status_code == 200, resp.text
    corpo = resp.json()
    assert corpo["acao_executada"] is True
    assert corpo["dados_atualizados"] is True

    # Saldo debitado em 500.00
    conta_atualizada = client.get(f"/contas-bancarias/{conta['id']}", headers=headers).json()
    assert Decimal(conta_atualizada["valor_conta_atual"]) == Decimal("1500.00")

    # Meta persistida
    metas = client.get("/metas-financeiras/", headers=headers).json()
    assert any(m["nome"] == "Reserva de Emergência" for m in metas)


def test_assistente_modo_contingencia_sem_api_key(
    client: TestClient,
    monkeypatch,
) -> None:
    dados_user, headers, _ = _criar_usuario_e_conta(client, saldo_inicial="4250.50")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    resp = client.post(
        "/assistente/chat",
        headers=headers,
        json={"mensagem": "Como está meu saldo e meus alertas?", "historico": []},
    )
    assert resp.status_code == 200, resp.text
    corpo = resp.json()
    assert corpo["acao_executada"] is False
    assert corpo["dados_atualizados"] is False
    assert "4.250,50" in corpo["resposta"]
    assert "Banco Principal" in corpo["resposta"]
    assert dados_user["cpf"] not in corpo["resposta"]
    assert dados_user["email"] not in corpo["resposta"]


def test_widget_chat_ia_presente_no_frontend() -> None:
    raiz = Path(__file__).resolve().parents[2] / "frontend"
    html = (raiz / "index.html").read_text(encoding="utf-8")
    js = (raiz / "js" / "dashboard.js").read_text(encoding="utf-8")
    css = (raiz / "css" / "style.css").read_text(encoding="utf-8")

    assert 'id="btn-abrir-chat-ia"' in html
    assert 'id="chat-ia-widget"' in html
    assert "Como está meu saldo e meus alertas?" in html
    assert "Gastei R$ 85 no mercado hoje" in html
    assert "Investir R$ 500 em CDB" in html
    assert "Agendar conta fixa de internet R$ 120 dia 15" in html
    assert '"/assistente/chat"' in js
    assert "dados_atualizados" in js
    assert ".chat-ia-widget" in css

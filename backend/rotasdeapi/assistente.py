"""Rotas protegidas do Assistente Financeiro Inteligente (Gemini API)."""

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from autenticacao import obter_usuario_logado
from database import get_db
from esquema import AssistenteChatRequest, AssistenteChatResponse
from models import Usuario
from servicos.assistente_ia import processar_mensagem_assistente


router = APIRouter(
    prefix="/assistente",
    tags=["Assistente Financeiro IA"],
)


@router.post(
    "/chat",
    response_model=AssistenteChatResponse,
    summary="Conversar com o Assistente Financeiro Inteligente",
)
def conversar_com_assistente(
    dados: AssistenteChatRequest,
    db: Session = Depends(get_db),
    usuario_logado: Usuario = Depends(obter_usuario_logado),
):
    """Recebe uma mensagem do usuário autenticado, analisa seus dados financeiros
    reais e executa ações autorizadas via Function Calling quando solicitado.
    """
    return processar_mensagem_assistente(
        mensagem=dados.mensagem,
        historico=dados.historico,
        db=db,
        usuario=usuario_logado,
    )

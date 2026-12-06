import json
from dataclasses import asdict
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from core.identity import Identity
from services.private_chat import PrivateChatService
from services.chat_service import MaterialContext


def test_commit_uses_verified_owner_and_restores_only_this_chats_context():
    provider = MagicMock()
    provider.send_message.return_value = "Respuesta privada"
    svc = PrivateChatService(Identity("account", False, MagicMock()), lambda: provider)
    session = {"id": "chat", "language": "es", "revision": 3, "material": None}
    previous = [{"prompt":"foto anterior","answer":"vidrio"}]
    with patch.object(svc, "_session", return_value=session), patch.object(svc, "_turns", return_value=previous), \
            patch("services.private_chat.save_change", return_value=True) as writer:
        answer = svc.send_turn("chat", "pregunta", "pregunta")
    provider.start_chat.return_value.restore_turn.assert_called_once_with("foto anterior", "vidrio")
    owner, payload = writer.call_args.args
    assert owner == "account"
    assert payload["chat_id"] == "chat" and payload["expected"] == 3
    assert answer["response"] == payload["p_answer"] == "Respuesta privada"


def test_local_decision_and_retry_never_invoke_the_model():
    factory = MagicMock()
    svc = PrivateChatService(Identity("guest", True, MagicMock()), factory)
    session = {"id":"chat","revision":1,"language":"es"}
    with patch.object(svc, "_session", return_value=session), patch("services.private_chat.save_change", return_value=True):
        svc.send_turn("chat","photo","",local_answer="Acerca el objeto.")
    with patch.object(svc, "_session", return_value=session):
        query = svc.db.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value
        query.execute.return_value.data = [{"answer":"Acerca el objeto."}]
        assert svc.send_turn("chat","photo","",request_id="retry")["response"] == "Acerca el objeto."
    factory.assert_not_called()


def test_latest_photo_replaces_the_previous_one_and_survives_the_history_window():
    provider = MagicMock()
    provider.send_message.return_value = "Parece papel."
    svc = PrivateChatService(Identity("guest", True, MagicMock()), lambda: provider)
    old = {"material_type": "glass", "is_recyclable": True, "material_info": "old guidance"}
    session = {"id": "chat", "revision": 13, "language": "es", "material": old}
    paper = MaterialContext("paper", True, "keep dry", source="photo_classifier", classifier_score=0.85)
    history = [{"prompt": "earlier question", "answer": "earlier answer"}] * 12
    with patch.object(svc, "_session", return_value=session), patch.object(svc, "_turns", return_value=history), \
            patch("services.private_chat.save_change", return_value=True) as writer:
        svc.send_turn("chat", "¿Qué es esto?", "¿Qué es esto?", paper)
        payload = writer.call_args.args[1]
        assert payload["new_material"] == asdict(paper)
        assert payload["p_question"] == "¿Qué es esto?"
        session["material"] = payload["new_material"]
        svc.send_turn("chat", "¿Y si está mojado?", "¿Y si está mojado?")
    for call in provider.send_message.call_args_list:
        evidence = json.loads(call.args[1])["latest_evidence"]
        assert evidence["source"] == "photo_classifier" and evidence["material_type"] == "paper"
        assert "old guidance" not in call.args[1]
    assert "keep dry" not in provider.start_chat.call_args.args[0]
    assert writer.call_args.args[1]["p_prompt"] == "¿Y si está mojado?"


def test_failed_commit_never_returns_an_unsaved_assistant_reply():
    svc = PrivateChatService(Identity("guest", True, MagicMock()), MagicMock())
    with patch("services.private_chat.save_change", return_value=False), pytest.raises(HTTPException) as exc:
        svc._commit({"id":"chat","revision":0,"language":"en"}, prompt="message", question="question", answer="answer")
    assert exc.value.status_code == 409

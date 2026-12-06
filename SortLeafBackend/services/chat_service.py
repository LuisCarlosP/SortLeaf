import json
import logging
import re
from typing import Dict, Any, Optional, List
from dataclasses import asdict, dataclass

from config.settings import CHAT_PROMPTS, MATERIAL_TRANSLATIONS, get_recyclable_info
from exceptions.validation_exceptions import ValidationError
from core.protocols.chat import ChatProviderProtocol, ChatSessionRepositoryProtocol

logger = logging.getLogger(__name__)

_IDENTIFICATION_ONLY = re.compile(
    r"(?:qu[eé] es(?: esto| eso)?|qu[eé] material es(?: esto)?|es reciclable|"
    r"what(?: is|'s) (?:this|it)|what material is (?:this|it)|is (?:it|this) recyclable)", re.I
)
_PHOTO_REQUEST = re.compile(
    r"\b(?:(?:sube|subir|adjunta|adjuntar|envía|enviar|comparte|compartir)\s+"
    r"(?:(?:una?|la|otra)\s+)?(?:foto(?:grafía)?|imagen)|"
    r"(?:upload|attach|send|share)\s+(?:(?:me|us)\s+)?(?:(?:a|an|the|another)\s+)?(?:photo|image|picture))\b",
    re.I,
)


@dataclass
class MaterialContext:
    material_type: str
    is_recyclable: Optional[bool]
    material_info: str
    source: str = "material_context"
    classifier_score: Optional[float] = None
    scan: Optional[dict] = None

    def with_question(self, question: str) -> str:
        evidence = {key: value for key, value in asdict(self).items() if value is not None and value != ""}
        return json.dumps({"latest_evidence": evidence, "question": question}, ensure_ascii=False)

    def check_photo_reply(self, reply: str, question: str, language: str) -> str:
        if self.source != "photo_classifier" or not _PHOTO_REQUEST.search(reply):
            return reply
        intent = question.strip(" ¿?!.\t\n")
        if intent and not _IDENTIFICATION_ONLY.fullmatch(intent):
            return reply
        # A generic upload request cannot answer a photo-only identification.
        # Use the classifier's own catalog, including its limits for unknown waste.
        labels = MATERIAL_TRANSLATIONS[language]
        if self.material_type not in labels:
            return reply
        _, guidance = get_recyclable_info(self.material_type, language)
        if self.material_type == "trash":
            return guidance
        name = labels[self.material_type]
        observation = f"Por la foto, parece {name}." if language == "es" else f"From the photo, it looks like {name}."
        return f"{observation} {guidance}"


class ChatService:
    
    def __init__(
        self,
        chat_provider: Optional[ChatProviderProtocol] = None,
        session_repository: Optional[ChatSessionRepositoryProtocol] = None
    ):
        if chat_provider is None:
            from services.providers.groq_provider import GroqChatProvider
            chat_provider = GroqChatProvider()
        
        if session_repository is None:
            from services.chat_session_repository import InMemoryChatSessionRepository
            session_repository = InMemoryChatSessionRepository()
        
        self._provider = chat_provider
        self._repository = session_repository
        logger.info("ChatService initialized with dependency injection")

    def _translate_material(self, material_type: str, language: str) -> str:
        if language in MATERIAL_TRANSLATIONS:
            return MATERIAL_TRANSLATIONS[language].get(material_type, material_type)
        return material_type

    def _build_system_context(
        self,
        language: str = "en"
    ) -> str:
        lang_key = language if language in ["en", "es"] else "en"
        
        return "\n".join([
            CHAT_PROMPTS["identity"][f"description_{lang_key}"],
            *CHAT_PROMPTS["behavior_rules"][lang_key],
        ])

    def _get_welcome_message(
        self,
        material_context: Optional[MaterialContext],
        language: str
    ) -> str:
        if material_context:
            translated = self._translate_material(material_context.material_type, language)
            return CHAT_PROMPTS["messages"]["welcome_message"][language].format(
                material_type=translated
            )
        return CHAT_PROMPTS["messages"]["no_material"][language]

    def create_chat_session(
        self,
        session_id: str,
        material_context: Optional[MaterialContext] = None,
        language: str = "en"
    ) -> Dict[str, Any]:
        if language not in ["en", "es"]:
            language = "en"
        
        system_context = self._build_system_context(language)
        chat = self._provider.start_chat(system_context)
        
        session_data = {
            "chat": chat,
            "material_context": material_context,
            "language": language,
            "system_context": system_context,
            "history": []
        }
        self._repository.save(session_id, session_data)
        
        logger.info(f"Chat session created: {session_id}")
        
        return {
            "session_id": session_id,
            "message": self._get_welcome_message(material_context, language),
            "language": language
        }

    def require_session(self, session_id):
        self.get_chat_history(session_id)

    def send_turn(self, session_id, prompt, question, material=None, activity=None, request_id=None, local_answer=None, language=None):
        if material:
            self.update_material_context(session_id, material)
        return self.send_message(session_id, prompt, question=question, language=language, local_answer=local_answer)

    def send_message(self, session_id: str, message: str, *, question: Optional[str] = None,
                     language: Optional[str] = None, local_answer: Optional[str] = None) -> Dict[str, Any]:
        try:
            session = self._repository.get(session_id)
            if not session:
                raise ValidationError("Chat session not found. Please create a session first.")
            
            chat = session["chat"]
            language = language or session["language"]
            material = session.get("material_context")
            full_message = material.with_question(message) if material else message
            
            response_text = local_answer or self._provider.send_message(chat, full_message)
            if response_text is None:
                logger.warning(f"Response blocked for session {session_id}")
                response_text = CHAT_PROMPTS["messages"]["off_topic"][language]
            elif material:
                response_text = material.check_photo_reply(response_text, message if question is None else question, language)
            
            session["history"].append({"role": "user", "content": message})
            session["history"].append({"role": "assistant", "content": response_text})
            self._repository.save(session_id, session)
            
            logger.info(f"Message processed: {session_id}")
            
            return {
                "response": response_text,
                "session_id": session_id,
                "on_topic": True
            }
            
        except ValidationError as e:
            logger.warning(f"Validation error: {e}")
            return {
                "response": str(e),
                "session_id": session_id,
                "error": str(e)
            }
        except Exception as e:
            logger.error(f"Error processing message: {e}")
            session = self._repository.get(session_id)
            language = session["language"] if session else "en"
            error_msg = CHAT_PROMPTS["messages"]["error"][language]
            
            return {
                "response": error_msg,
                "session_id": session_id,
                "error": str(e)
            }

    def get_chat_history(self, session_id: str) -> List[Dict[str, str]]:
        session = self._repository.get(session_id)
        if not session:
            raise ValidationError("Chat session not found")
        return session["history"]

    def delete_chat_session(self, session_id: str) -> bool:
        deleted = self._repository.delete(session_id)
        if deleted:
            logger.info(f"Session deleted: {session_id}")
        return deleted

    def update_material_context(
        self,
        session_id: str,
        material_context: MaterialContext
    ) -> Dict[str, Any]:
        session = self._repository.get(session_id)
        if not session:
            raise ValidationError("Chat session not found")
        
        language = session["language"]
        
        session["material_context"] = material_context
        
        self._repository.save(session_id, session)
        
        logger.info(f"Material context updated: {session_id}")
        
        return {
            "session_id": session_id,
            "message": self._get_welcome_message(material_context, language),
            "updated": True
        }

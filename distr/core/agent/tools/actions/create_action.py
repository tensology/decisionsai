"""
Create Action Tool for LangChain.

This tool creates a new action in the action manager.
"""

from typing import Any, Optional
from langchain.tools import BaseTool
from pydantic import BaseModel, Field
import logging
import re
import json
from distr.core.actions.naming import (
    generate_trigger_words,
    get_next_title,
    number_to_word,
    word_to_number,
)
from distr.core.db import get_session, Action

logger = logging.getLogger(__name__)


class CreateActionInput(BaseModel):
    """Input schema for create_action tool."""
    text: Optional[str] = Field(default="", description="The full user request text (used to extract action name if provided)")


class CreateActionTool(BaseTool):
    """Tool for creating a new action."""
    
    name: str = "create_action"
    description: str = """Create a new action in the action manager.
    
    Usage:
    - "create a new action" -> Automatically names it based on sequence (e.g. "five" -> "six")
    - "create action 'My Action'" -> Creates action named "My Action"
    """
    args_schema: type[BaseModel] = CreateActionInput
    event_queue: Any = Field(default=None, exclude=True)

    def __init__(self, event_queue=None, **data):
        super().__init__(**data)
        if event_queue:
            self.event_queue = event_queue
            
    def get_triggers(self) -> list[str]:
        """Get triggers for create action."""
        return [
            "create action", "create a action", "new action", 
            "make a action", "create the action"
        ]
    
    def _run(self, text: str = "", **kwargs) -> str:
        """Execute create action."""
        try:
            # Step 1: Determine Title
            title = None
            
            # Check for explicit title in text
            # Regex to catch "action 'Title'" or 'action "Title"'
            title_match = re.search(r"action\s+['\"](.+?)['\"]", text, re.IGNORECASE)
            if title_match:
                title = title_match.group(1)
            else:
                # Step 2: Check previous actions for auto-naming
                # Search backwards for the first action that looks like a sequence (e.g., "one", "Action 5")
                session = get_session()
                try:
                    # Get recent actions (limit 50 to be safe)
                    recent_actions = session.query(Action).order_by(Action.id.desc()).limit(50).all()
                    
                    found_iterable = False
                    for action in recent_actions:
                        next_title = get_next_title(action.title)
                        if next_title:
                            title = next_title
                            found_iterable = True
                            break
                    
                    # If no iterable action found in history (or history empty), default to "one"
                    if not found_iterable:
                        title = "one"
                finally:
                    session.close()
            
            # Step 3: Save to Database
            session = get_session()
            new_action_id = None
            try:
                trigger_words_json = generate_trigger_words(title)
                new_action = Action(
                    title=title,
                    description=f"Created via voice command",
                    additional_trigger_words=trigger_words_json,
                    is_instruction=False,
                    instruction_text=None,
                    action="{}",  # Default empty JSON object
                    recording_filename=None
                )
                session.add(new_action)
                session.commit()
                new_action_id = new_action.id
                
                # Emit event if queue is available
                if self.event_queue:
                    try:
                        self.event_queue.put(('action_created', {'id': new_action_id, 'title': title}))
                        logger.info(f"Emitted action_created event for ID: {new_action_id}")
                    except Exception as e:
                        logger.error(f"Failed to emit action_created event: {e}")
                        
                return f"Successfully created action: '{title}'. You can now record it by saying 'Start recording' or use it by saying 'Action {title}'."
            except Exception as e:
                session.rollback()
                raise e
            finally:
                session.close()
                
        except Exception as e:
            logger.error(f"Error creating action: {e}", exc_info=True)
            return f"Error creating action: {str(e)}"
    
    async def _arun(self, text: str = "", **kwargs) -> str:
        return self._run(text=text)








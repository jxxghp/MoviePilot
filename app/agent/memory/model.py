"""
定义需要 LangChain 消息类型的会话记忆模型。
"""

from datetime import datetime
from typing import List, Optional

from langchain_core.messages import BaseMessage
from pydantic import BaseModel, ConfigDict, Field, field_serializer


class ConversationMemory(BaseModel):
    """
    对话记忆模型

    消息字段依赖 langchain_core，因此模型归属智能体记忆模块；普通 schema 导入不加载 LangChain。
    """

    session_id: str = Field(description="会话ID")
    user_id: Optional[str] = Field(default=None, description="用户ID")
    owner_user_id: Optional[str] = Field(default=None, description="持久化会话原始归属，缓存复用时再次校验")
    owner_username: Optional[str] = Field(default=None, description="无 ID 旧记录的用户名归属")
    messages: List[BaseMessage] = Field(default_factory=list, description="消息列表")
    updated_at: datetime = Field(default_factory=datetime.now, description="更新时间")

    model_config = ConfigDict()

    @field_serializer("updated_at", when_used="json")
    def serialize_datetime(self, value: datetime) -> str:
        """
        把记忆更新时间序列化为标准日期字符串。
        """
        return value.isoformat()

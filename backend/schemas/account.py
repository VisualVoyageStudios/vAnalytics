from pydantic import BaseModel, Field
from typing import Optional

class AccountCreate(BaseModel):
    account_name: str = Field(max_length=100)
    broker: str = Field(max_length=100)
    server: Optional[str] = Field(default="", max_length=100)
    account_number: Optional[str] = Field(default="", max_length=100)
    # Accepted for backwards compatibility with the old form, but never stored
    investor_password: Optional[str] = Field(default="", max_length=200)

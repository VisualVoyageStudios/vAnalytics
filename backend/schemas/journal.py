from pydantic import BaseModel, Field

class JournalCreate(BaseModel):

    trade_id: str = Field(min_length=1, max_length=64)

    emotion: str = Field(max_length=50)

    lesson: str = Field(max_length=2000)

    mistake: str = Field(max_length=2000)

    rating: str = Field(max_length=10)

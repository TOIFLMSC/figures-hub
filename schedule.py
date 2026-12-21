"""User controls scheduling, process owner controls permission and hard caps."""
from pydantic import BaseModel, Field
import storage as s


class Schedule(BaseModel):
    hour:int=Field(10,ge=0,le=23)
    interval:int=Field(60,ge=60,le=3600)
    store_days:int=Field(0,ge=0,le=365)
    daily_limit:int=Field(12,ge=0,le=10000)
    active:bool=True


def read(c):
    import os
    return s.meta(c,'schedule',Schedule(daily_limit=min(10000,int(os.getenv('TIRAZH_CALLS_PER_DAY','12')))).model_dump())

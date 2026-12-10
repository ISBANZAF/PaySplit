
from app.database.base import Base
from app.database.connection import engine
from app.database import models

def initialize_database():
    Base.metadata.create_all(bind=engine)
    print("PaySplit database initialized successfully!")

if __name__ == "__main__":
    initialize_database()

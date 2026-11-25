from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import relationship

Base = declarative_base()

class CodeFile(Base):
  __tablename__ = 'code_files'
  id = Column(Integer, primary_key=True)
  file_path = Column(String, nullable=False, unique=True)
  content = Column(Text, nullable=False)
  language = Column(String)
  last_updated = Column(DateTime)


class Commit(Base):
  __tablename__ = 'commits'
  id = Column(Integer, primary_key=True)
  hash = Column(String, nullable=False, unique=True)
  message = Column(Text)
  author = Column(String)
  date = Column(DateTime)


class FileCommit(Base):
  __tablename__ = 'file_commits'
  __table_args__ = (UniqueConstraint('file_id', 'commit_id', name='uq_file_commit'),)
  id = Column(Integer, primary_key=True)
  file_id = Column(Integer, ForeignKey('code_files.id'))
  commit_id = Column(Integer, ForeignKey('commits.id'))
  diff_text = Column(Text)
  file = relationship('CodeFile')
  commit = relationship('Commit')

from datetime import datetime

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


class Review(Base):
  """The latest generated review for one file change. At most one per file_commit."""
  __tablename__ = 'reviews'
  id = Column(Integer, primary_key=True)
  file_commit_id = Column(Integer, ForeignKey('file_commits.id'), nullable=False, unique=True)
  # Hash of everything sent to the model. A different hash means the stored
  # review is stale (diff, context, prompt or model changed).
  input_hash = Column(String, nullable=False)
  model = Column(String)
  review_text = Column(Text, nullable=False)
  created_at = Column(DateTime, default=datetime.now)
  file_commit = relationship('FileCommit')


class Changeset(Base):
  """A set of file diffs submitted through the API for review."""
  __tablename__ = 'changesets'
  id = Column(Integer, primary_key=True)
  commit_message = Column(Text)
  # pending -> running -> completed | partial | failed
  status = Column(String, nullable=False, default='pending', index=True)
  error = Column(Text)  # set when the whole run failed or was interrupted
  created_at = Column(DateTime, default=datetime.now)
  completed_at = Column(DateTime)
  files = relationship('ChangesetFile', back_populates='changeset',
                       cascade='all, delete-orphan', order_by='ChangesetFile.id')


class ChangesetFile(Base):
  __tablename__ = 'changeset_files'
  id = Column(Integer, primary_key=True)
  changeset_id = Column(Integer, ForeignKey('changesets.id'), nullable=False, index=True)
  path = Column(String, nullable=False)
  diff_text = Column(Text, nullable=False)
  # pending -> completed | failed | skipped
  status = Column(String, nullable=False, default='pending')
  review_text = Column(Text)
  error = Column(Text)  # failure or skip reason
  changeset = relationship('Changeset', back_populates='files')

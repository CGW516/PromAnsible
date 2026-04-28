# -*- coding: utf-8 -*-
from __future__ import unicode_literals

import threading
import time
import json
import os
import sys
import sqlite3
import zmq

from datetime import datetime
from Queue import Queue, Empty

from monitorLog import getMonitorLogger
logger = getMonitorLogger()

try:
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'monitor.settings')
    import django
    django.setup()
    from models import mn_AlertAutoRecoveryHistory
    DJANGO_AVAILABLE = True
except Exception as e:
    logger.error("alert_history_writer: Django init failed: %s" % str(e))
    DJANGO_AVAILABLE = False

BATCH_SIZE = 100
FLUSH_INTERVAL = 5.0
MAX_QUEUE_SIZE = 10000
ALERT_HISTORY_RESULT_PORT = 9998

FALLBACK_DB_PATH = '/storage/log/alert_history_fallback.db'
FALLBACK_SYNC_INTERVAL = 5.0
ALERT_HISTORY_FALLBACK_LOG = '/storage/log/alert_history_fallback.log'
FALLBACK_LOG_CHECK_INTERVAL = 5.0


class AlertHistoryFallbackStore(object):
    def __init__(self, db_path=FALLBACK_DB_PATH):
        self.db_path = db_path
        self._init_db()

    def _init_db(self):
        try:
            db_dir = os.path.dirname(self.db_path)
            if not os.path.exists(db_dir):
                os.makedirs(db_dir)
            
            conn = sqlite3.connect(self.db_path)
            cursor = conn.cursor()
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS pending_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    action TEXT NOT NULL,
                    data TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_created_at ON pending_records(created_at)')
            conn.commit()
            conn.close()
            logger.error("AlertHistoryFallbackStore: initialized at %s" % self.db_path)
        except Exception as e:
            logger.error("AlertHistoryFallbackStore: init error: %s" % str(e))

    def store(self, action, data):
        try:
            conn = sqlite3.connect(self.db_path)
            cursor = conn.cursor()
            cursor.execute(
                'INSERT INTO pending_records (action, data) VALUES (?, ?)',
                (action, json.dumps(data))
            )
            conn.commit()
            conn.close()
            logger.error("AlertHistoryFallbackStore: stored record with action=%s" % action)
            return True
        except Exception as e:
            logger.error("AlertHistoryFallbackStore: store error: %s" % str(e))
            return False

    def get_pending_batch(self, limit=BATCH_SIZE):
        try:
            conn = sqlite3.connect(self.db_path)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                'SELECT id, action, data FROM pending_records ORDER BY created_at ASC LIMIT ?',
                (limit,)
            )
            rows = cursor.fetchall()
            conn.close()
            
            result = []
            for row in rows:
                try:
                    result.append({
                        'id': row['id'],
                        'action': row['action'],
                        'data': json.loads(row['data'])
                    })
                except:
                    pass
            return result
        except Exception as e:
            logger.error("AlertHistoryFallbackStore: get_pending_batch error: %s" % str(e))
            return []

    def remove_records(self, ids):
        if not ids:
            return
        try:
            conn = sqlite3.connect(self.db_path)
            cursor = conn.cursor()
            placeholders = ','.join(['?'] * len(ids))
            cursor.execute(
                'DELETE FROM pending_records WHERE id IN (%s)' % placeholders,
                ids
            )
            conn.commit()
            conn.close()
            logger.error("AlertHistoryFallbackStore: removed %d records" % len(ids))
        except Exception as e:
            logger.error("AlertHistoryFallbackStore: remove_records error: %s" % str(e))


class AlertHistoryWriter(object):
    _instance = None
    _lock = threading.Lock()

    def __new__(cls, *args, **kwargs):
        if not cls._instance:
            with cls._lock:
                if not cls._instance:
                    cls._instance = super(AlertHistoryWriter, cls).__new__(cls)
        return cls._instance

    def __init__(self):
        if hasattr(self, '_initialized') and self._initialized:
            return
        
        self._initialized = True
        self._running = False
        
        self._create_queue = Queue(maxsize=MAX_QUEUE_SIZE)
        self._update_queue = Queue(maxsize=MAX_QUEUE_SIZE)
        self._zmq_queue = Queue(maxsize=MAX_QUEUE_SIZE * 2)
        
        self._fallback_store = AlertHistoryFallbackStore()
        
        self._log_file_position = 0
        self._processed_log_entries = set()
        self._log_position_file = '/storage/log/alert_history_fallback.pos'
        self._load_log_position()
        
        self._create_worker = None
        self._update_worker = None
        self._zmq_worker = None
        self._fallback_sync_worker = None
        self._log_reader_worker = None

    def _load_log_position(self):
        try:
            if os.path.exists(self._log_position_file):
                with open(self._log_position_file, 'r') as f:
                    pos_str = f.read().strip()
                    if pos_str:
                        self._log_file_position = int(pos_str)
        except:
            pass

    def _save_log_position(self):
        try:
            log_dir = os.path.dirname(self._log_position_file)
            if not os.path.exists(log_dir):
                os.makedirs(log_dir)
            with open(self._log_position_file, 'w') as f:
                f.write(str(self._log_file_position))
        except:
            pass

    def start(self):
        if self._running:
            return
        
        self._running = True
        
        self._create_worker = threading.Thread(target=self._batch_create_worker)
        self._create_worker.daemon = True
        self._create_worker.start()
        
        self._update_worker = threading.Thread(target=self._batch_update_worker)
        self._update_worker.daemon = True
        self._update_worker.start()
        
        self._zmq_worker = threading.Thread(target=self._zmq_receiver_worker)
        self._zmq_worker.daemon = True
        self._zmq_worker.start()
        
        self._fallback_sync_worker = threading.Thread(target=self._fallback_sync_worker)
        self._fallback_sync_worker.daemon = True
        self._fallback_sync_worker.start()
        
        self._log_reader_worker = threading.Thread(target=self._log_reader_worker)
        self._log_reader_worker.daemon = True
        self._log_reader_worker.start()
        
        logger.error("AlertHistoryWriter: started with batch_size=%d, flush_interval=%.1fs" % (BATCH_SIZE, FLUSH_INTERVAL))

    def stop(self):
        self._running = False
        time.sleep(1)
        logger.error("AlertHistoryWriter: stopped")

    def _parse_datetime(self, dt_value):
        if isinstance(dt_value, datetime):
            return dt_value
        if isinstance(dt_value, basestring):
            try:
                if '.' in dt_value:
                    dt_value = dt_value.split('.')[0]
                if '+' in dt_value:
                    dt_value = dt_value.split('+')[0]
                dt_value = dt_value.replace('T', ' ')
                return datetime.strptime(dt_value, '%Y-%m-%d %H:%M:%S')
            except:
                pass
        return datetime.now()

    def _try_enqueue(self, queue, data, action='unknown'):
        try:
            queue.put(data, block=False)
            return True
        except:
            logger.error("AlertHistoryWriter: queue full for action=%s, using fallback store" % action)
            if self._fallback_store.store(action, data):
                return True
            logger.error("AlertHistoryWriter: fallback store also failed, dropping record")
            return False

    def create_history(self, alert_fingerprint, alert_name, alert_instance, alert_status, trigger_time, 
                       executed_roles=None, target_hosts=None):
        if not self._running:
            self.start()

        try:
            data = {
                'action': 'create',
                'alert_fingerprint': alert_fingerprint,
                'alert_name': alert_name,
                'alert_instance': alert_instance,
                'alert_status': alert_status,
                'trigger_time': trigger_time,
                'executed_roles': json.dumps(executed_roles) if executed_roles else None,
                'target_hosts': json.dumps(target_hosts) if target_hosts else None,
                'status': mn_AlertAutoRecoveryHistory.STATUS_PENDING,
                'created_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            }
            return self._try_enqueue(self._create_queue, data, 'create')
        except Exception as e:
            logger.error("AlertHistoryWriter: create_history error: %s" % str(e))
            return False

    def update_started(self, alert_fingerprint, alert_name=None, alert_instance=None, trigger_time=None):
        if not self._running:
            self.start()

        try:
            data = {
                'action': 'update_started',
                'alert_fingerprint': alert_fingerprint,
                'alert_name': alert_name,
                'alert_instance': alert_instance,
                'trigger_time': trigger_time,
                'start_time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                'status': mn_AlertAutoRecoveryHistory.STATUS_RUNNING,
            }
            return self._try_enqueue(self._update_queue, data, 'update_started')
        except Exception as e:
            logger.error("AlertHistoryWriter: update_started error: %s" % str(e))
            return False

    def update_completed(self, alert_fingerprint, alert_name=None, alert_instance=None, trigger_time=None,
                         success=True, execution_result=None, error_message=None, duration_seconds=None):
        if not self._running:
            self.start()

        try:
            data = {
                'action': 'update_completed',
                'alert_fingerprint': alert_fingerprint,
                'alert_name': alert_name,
                'alert_instance': alert_instance,
                'trigger_time': trigger_time,
                'end_time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                'status': mn_AlertAutoRecoveryHistory.STATUS_SUCCESS if success else mn_AlertAutoRecoveryHistory.STATUS_FAILED,
                'execution_result': execution_result,
                'error_message': error_message,
                'duration_seconds': duration_seconds,
            }
            return self._try_enqueue(self._update_queue, data, 'update_completed')
        except Exception as e:
            logger.error("AlertHistoryWriter: update_completed error: %s" % str(e))
            return False

    def update_skipped(self, alert_fingerprint, alert_name=None, alert_instance=None, trigger_time=None, reason=None):
        if not self._running:
            self.start()

        try:
            data = {
                'action': 'update_skipped',
                'alert_fingerprint': alert_fingerprint,
                'alert_name': alert_name,
                'alert_instance': alert_instance,
                'trigger_time': trigger_time,
                'status': mn_AlertAutoRecoveryHistory.STATUS_SKIPPED,
                'error_message': reason,
            }
            return self._try_enqueue(self._update_queue, data, 'update_skipped')
        except Exception as e:
            logger.error("AlertHistoryWriter: update_skipped error: %s" % str(e))
            return False

    def _zmq_receiver_worker(self):
        context = zmq.Context()
        socket = context.socket(zmq.PULL)
        socket.bind("tcp://*:%s" % ALERT_HISTORY_RESULT_PORT)
        
        logger.error("AlertHistoryWriter: ZMQ receiver started on port %d" % ALERT_HISTORY_RESULT_PORT)
        
        while self._running:
            try:
                message = socket.recv_json(flags=zmq.NOBLOCK)
                logger.error("AlertHistoryWriter: received ZMQ message: %s" % json.dumps(message))
                
                action = message.get('action')
                fingerprint = message.get('fingerprint')
                
                if action == 'started' and fingerprint:
                    self.update_started(
                        alert_fingerprint=fingerprint,
                        alert_name=message.get('alert_name'),
                        alert_instance=message.get('alert_instance')
                    )
                elif action == 'completed' and fingerprint:
                    self.update_completed(
                        alert_fingerprint=fingerprint,
                        alert_name=message.get('alert_name'),
                        alert_instance=message.get('alert_instance'),
                        success=message.get('success', True),
                        execution_result=message.get('execution_result'),
                        error_message=message.get('error_message'),
                        duration_seconds=message.get('duration_seconds')
                    )
                    
            except zmq.Again:
                time.sleep(0.1)
                continue
            except Exception as e:
                logger.error("AlertHistoryWriter: ZMQ receiver error: %s" % str(e))
                time.sleep(1)
        
        socket.close()
        context.term()

    def _batch_create_worker(self):
        while self._running:
            batch = []
            try:
                for _ in range(BATCH_SIZE):
                    try:
                        item = self._create_queue.get(timeout=FLUSH_INTERVAL)
                        batch.append(item)
                    except Empty:
                        break
                
                if batch:
                    self._flush_create_batch(batch)
                    
            except Exception as e:
                logger.error("AlertHistoryWriter: batch_create_worker error: %s" % str(e))
                time.sleep(1)

    def _flush_create_batch(self, batch):
        if not DJANGO_AVAILABLE:
            logger.error("AlertHistoryWriter: Django not available, storing to fallback")
            for data in batch:
                self._fallback_store.store(data['action'], data)
            return
        
        try:
            records = []
            for data in batch:
                try:
                    fingerprint = data.get('alert_fingerprint')
                    
                    existing = mn_AlertAutoRecoveryHistory.objects.filter(alert_fingerprint=fingerprint).first()
                    if existing:
                        logger.error("AlertHistoryWriter: record already exists for fingerprint=%s, skipping" % fingerprint)
                        continue
                    
                    record = mn_AlertAutoRecoveryHistory(
                        alert_fingerprint=fingerprint,
                        alert_name=data['alert_name'],
                        alert_instance=data['alert_instance'],
                        alert_status=data['alert_status'],
                        trigger_time=self._parse_datetime(data['trigger_time']),
                        executed_roles=data.get('executed_roles'),
                        target_hosts=data.get('target_hosts'),
                        status=data['status'],
                    )
                    records.append(record)
                except Exception as e:
                    logger.error("AlertHistoryWriter: create record error: %s" % str(e))
            
            if records:
                mn_AlertAutoRecoveryHistory.objects.bulk_create(records)
                logger.error("AlertHistoryWriter: flushed %d create records" % len(records))
        except Exception as e:
            logger.error("AlertHistoryWriter: flush_create_batch error: %s, storing to fallback" % str(e))
            for data in batch:
                self._fallback_store.store(data['action'], data)

    def _batch_update_worker(self):
        while self._running:
            batch = []
            try:
                for _ in range(BATCH_SIZE):
                    try:
                        item = self._update_queue.get(timeout=FLUSH_INTERVAL)
                        batch.append(item)
                    except Empty:
                        break
                
                if batch:
                    self._flush_update_batch(batch)
                    
            except Exception as e:
                logger.error("AlertHistoryWriter: batch_update_worker error: %s" % str(e))
                time.sleep(1)

    def _flush_update_batch(self, batch):
        if not DJANGO_AVAILABLE:
            logger.error("AlertHistoryWriter: Django not available, storing to fallback")
            for data in batch:
                self._fallback_store.store(data['action'], data)
            return
        
        try:
            updated_count = 0
            for data in batch:
                try:
                    action = data.get('action')
                    fingerprint = data.get('alert_fingerprint')
                    
                    try:
                        record = mn_AlertAutoRecoveryHistory.objects.get(alert_fingerprint=fingerprint)
                    except mn_AlertAutoRecoveryHistory.DoesNotExist:
                        logger.error("AlertHistoryWriter: record not found for update, fingerprint=%s, storing to fallback" % fingerprint)
                        self._fallback_store.store(action, data)
                        continue
                    
                    if action == 'update_started':
                        record.status = data['status']
                        record.start_time = self._parse_datetime(data['start_time'])
                    
                    elif action == 'update_completed':
                        record.status = data['status']
                        record.end_time = self._parse_datetime(data['end_time'])
                        if data.get('execution_result'):
                            record.execution_result = data['execution_result'][:4000] if len(data['execution_result']) > 4000 else data['execution_result']
                        if data.get('error_message'):
                            record.error_message = data['error_message'][:4000] if len(data['error_message']) > 4000 else data['error_message']
                        if data.get('duration_seconds'):
                            record.duration_seconds = data['duration_seconds']
                    
                    elif action == 'update_skipped':
                        record.status = data['status']
                        if data.get('error_message'):
                            record.error_message = data['error_message']
                    
                    record.save()
                    updated_count += 1
                    
                except Exception as e:
                    logger.error("AlertHistoryWriter: update record error: %s, storing to fallback" % str(e))
                    self._fallback_store.store(data.get('action', 'unknown'), data)
            
            if updated_count > 0:
                logger.error("AlertHistoryWriter: flushed %d update records" % updated_count)
        except Exception as e:
            logger.error("AlertHistoryWriter: flush_update_batch error: %s" % str(e))

    def _fallback_sync_worker(self):
        while self._running:
            try:
                time.sleep(FALLBACK_SYNC_INTERVAL)
                
                if not DJANGO_AVAILABLE:
                    continue
                
                pending = self._fallback_store.get_pending_batch(limit=BATCH_SIZE * 2)
                if not pending:
                    continue
                
                logger.error("AlertHistoryWriter: fallback sync found %d pending records" % len(pending))
                
                processed_ids = []
                
                for item in pending:
                    try:
                        action = item['action']
                        data = item['data']
                        
                        if action == 'create':
                            fingerprint = data.get('alert_fingerprint')
                            existing = mn_AlertAutoRecoveryHistory.objects.filter(alert_fingerprint=fingerprint).first()
                            if not existing:
                                record = mn_AlertAutoRecoveryHistory(
                                    alert_fingerprint=fingerprint,
                                    alert_name=data['alert_name'],
                                    alert_instance=data['alert_instance'],
                                    alert_status=data['alert_status'],
                                    trigger_time=self._parse_datetime(data['trigger_time']),
                                    executed_roles=data.get('executed_roles'),
                                    target_hosts=data.get('target_hosts'),
                                    status=data['status'],
                                )
                                record.save()
                            processed_ids.append(item['id'])
                        
                        elif action in ['update_started', 'update_completed', 'update_skipped']:
                            fingerprint = data.get('alert_fingerprint')
                            try:
                                record = mn_AlertAutoRecoveryHistory.objects.get(alert_fingerprint=fingerprint)
                                
                                if action == 'update_started':
                                    record.status = data['status']
                                    record.start_time = self._parse_datetime(data['start_time'])
                                
                                elif action == 'update_completed':
                                    record.status = data['status']
                                    record.end_time = self._parse_datetime(data['end_time'])
                                    if data.get('execution_result'):
                                        record.execution_result = data['execution_result'][:4000] if len(data['execution_result']) > 4000 else data['execution_result']
                                    if data.get('error_message'):
                                        record.error_message = data['error_message'][:4000] if len(data['error_message']) > 4000 else data['error_message']
                                    if data.get('duration_seconds'):
                                        record.duration_seconds = data['duration_seconds']
                                
                                elif action == 'update_skipped':
                                    record.status = data['status']
                                    if data.get('error_message'):
                                        record.error_message = data['error_message']
                                
                                record.save()
                                processed_ids.append(item['id'])
                            except mn_AlertAutoRecoveryHistory.DoesNotExist:
                                logger.error("AlertHistoryWriter: fallback sync: record not found for fingerprint=%s" % fingerprint)
                                
                    except Exception as e:
                        logger.error("AlertHistoryWriter: fallback sync error: %s" % str(e))
                
                if processed_ids:
                    self._fallback_store.remove_records(processed_ids)
                    logger.error("AlertHistoryWriter: fallback sync processed %d records" % len(processed_ids))
                    
            except Exception as e:
                logger.error("AlertHistoryWriter: fallback_sync_worker error: %s" % str(e))

    def _log_reader_worker(self):
        while self._running:
            try:
                time.sleep(FALLBACK_LOG_CHECK_INTERVAL)
                
                if not os.path.exists(ALERT_HISTORY_FALLBACK_LOG):
                    continue
                
                current_size = os.path.getsize(ALERT_HISTORY_FALLBACK_LOG)
                if current_size < self._log_file_position:
                    self._log_file_position = 0
                    self._processed_log_entries.clear()
                
                if current_size == self._log_file_position:
                    continue
                
                with open(ALERT_HISTORY_FALLBACK_LOG, 'r') as f:
                    f.seek(self._log_file_position)
                    new_lines = f.readlines()
                    self._log_file_position = f.tell()
                
                self._save_log_position()
                
                processed_count = 0
                for line in new_lines:
                    line = line.strip()
                    if not line:
                        continue
                    
                    try:
                        log_entry = json.loads(line)
                        entry_timestamp = log_entry.get('timestamp', '')
                        data = log_entry.get('data', {})
                        
                        action = data.get('action')
                        fingerprint = data.get('fingerprint', '')
                        
                        entry_key = "%s:%s:%s" % (fingerprint, action, entry_timestamp)
                        if entry_key in self._processed_log_entries:
                            continue
                        
                        if action == 'started' and fingerprint:
                            self.update_started(
                                alert_fingerprint=fingerprint,
                                alert_name=data.get('alert_name'),
                                alert_instance=data.get('alert_instance')
                            )
                            self._processed_log_entries.add(entry_key)
                            processed_count += 1
                        
                        elif action == 'completed' and fingerprint:
                            self.update_completed(
                                alert_fingerprint=fingerprint,
                                alert_name=data.get('alert_name'),
                                alert_instance=data.get('alert_instance'),
                                success=data.get('success', True),
                                execution_result=data.get('execution_result'),
                                error_message=data.get('error_message'),
                                duration_seconds=data.get('duration_seconds')
                            )
                            self._processed_log_entries.add(entry_key)
                            processed_count += 1
                            
                    except Exception as e:
                        logger.error("AlertHistoryWriter: log reader parse line error: %s" % str(e))
                        continue
                
                if len(self._processed_log_entries) > 10000:
                    self._processed_log_entries = set(list(self._processed_log_entries)[-5000:])
                
                if processed_count > 0:
                    logger.error("AlertHistoryWriter: log reader processed %d new entries" % processed_count)
                    
            except Exception as e:
                logger.error("AlertHistoryWriter: log_reader_worker error: %s" % str(e))


_history_writer = None

def get_alert_history_writer():
    global _history_writer
    if _history_writer is None:
        _history_writer = AlertHistoryWriter()
        _history_writer.start()
    return _history_writer

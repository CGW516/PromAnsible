# -*- coding: utf-8 -*-
from __future__ import unicode_literals

import threading
import time
import json
import os
import sys

from datetime import datetime
from Queue import Queue, Empty

from monitorLog import getMonitorLogger
logger = getMonitorLogger()

try:
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'monitor.settings')
    import django
    django.setup()
    from models import mn_AlertAutoRecoveryHistory
except Exception as e:
    logger.error("alert_history_writer: Django init failed: %s" % str(e))

BATCH_SIZE = 100
FLUSH_INTERVAL = 5.0
MAX_QUEUE_SIZE = 10000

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
        self._queue = Queue(maxsize=MAX_QUEUE_SIZE)
        self._update_queue = Queue(maxsize=MAX_QUEUE_SIZE)
        self._running = False
        self._worker_thread = None
        self._update_worker_thread = None

    def start(self):
        if self._running:
            return
        
        self._running = True
        self._worker_thread = threading.Thread(target=self._batch_write_worker)
        self._worker_thread.daemon = True
        self._worker_thread.start()
        
        self._update_worker_thread = threading.Thread(target=self._batch_update_worker)
        self._update_worker_thread.daemon = True
        self._update_worker_thread.start()
        
        logger.error("AlertHistoryWriter: started with batch_size=%d, flush_interval=%.1fs" % (BATCH_SIZE, FLUSH_INTERVAL))

    def stop(self):
        self._running = False
        if self._worker_thread:
            self._worker_thread.join(timeout=10)
        if self._update_worker_thread:
            self._update_worker_thread.join(timeout=10)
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

    def create_history(self, alert_name, alert_instance, alert_status, trigger_time, 
                       executed_roles=None, target_hosts=None):
        if not self._running:
            self.start()

        try:
            data = {
                'action': 'create',
                'alert_name': alert_name,
                'alert_instance': alert_instance,
                'alert_status': alert_status,
                'trigger_time': trigger_time,
                'executed_roles': json.dumps(executed_roles) if executed_roles else None,
                'target_hosts': json.dumps(target_hosts) if target_hosts else None,
                'status': mn_AlertAutoRecoveryHistory.STATUS_PENDING,
                'created_at': datetime.now(),
            }
            self._queue.put(data, block=False)
            return True
        except:
            logger.error("AlertHistoryWriter: create_history queue is full, dropping record")
            return False

    def update_started(self, alert_name, alert_instance, trigger_time):
        if not self._running:
            self.start()

        try:
            data = {
                'action': 'update_started',
                'alert_name': alert_name,
                'alert_instance': alert_instance,
                'trigger_time': trigger_time,
                'start_time': datetime.now(),
                'status': mn_AlertAutoRecoveryHistory.STATUS_RUNNING,
            }
            self._update_queue.put(data, block=False)
            return True
        except:
            logger.error("AlertHistoryWriter: update_started queue is full")
            return False

    def update_completed(self, alert_name, alert_instance, trigger_time, 
                         success=True, execution_result=None, error_message=None, duration_seconds=None):
        if not self._running:
            self.start()

        try:
            end_time = datetime.now()
            data = {
                'action': 'update_completed',
                'alert_name': alert_name,
                'alert_instance': alert_instance,
                'trigger_time': trigger_time,
                'end_time': end_time,
                'status': mn_AlertAutoRecoveryHistory.STATUS_SUCCESS if success else mn_AlertAutoRecoveryHistory.STATUS_FAILED,
                'execution_result': execution_result,
                'error_message': error_message,
                'duration_seconds': duration_seconds,
            }
            self._update_queue.put(data, block=False)
            return True
        except:
            logger.error("AlertHistoryWriter: update_completed queue is full")
            return False

    def update_skipped(self, alert_name, alert_instance, trigger_time, reason=None):
        if not self._running:
            self.start()

        try:
            data = {
                'action': 'update_skipped',
                'alert_name': alert_name,
                'alert_instance': alert_instance,
                'trigger_time': trigger_time,
                'status': mn_AlertAutoRecoveryHistory.STATUS_SKIPPED,
                'error_message': reason,
            }
            self._update_queue.put(data, block=False)
            return True
        except:
            logger.error("AlertHistoryWriter: update_skipped queue is full")
            return False

    def _batch_write_worker(self):
        while self._running:
            batch = []
            try:
                for _ in range(BATCH_SIZE):
                    try:
                        item = self._queue.get(timeout=FLUSH_INTERVAL)
                        batch.append(item)
                    except Empty:
                        break
                
                if batch:
                    self._flush_create_batch(batch)
                    
            except Exception as e:
                logger.error("AlertHistoryWriter: batch_write_worker error: %s" % str(e))
                time.sleep(1)

    def _flush_create_batch(self, batch):
        try:
            records = []
            for data in batch:
                try:
                    record = mn_AlertAutoRecoveryHistory(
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
            logger.error("AlertHistoryWriter: flush_create_batch error: %s" % str(e))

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
        try:
            updated_count = 0
            for data in batch:
                try:
                    action = data.get('action')
                    alert_name = data.get('alert_name')
                    alert_instance = data.get('alert_instance')
                    trigger_time = self._parse_datetime(data.get('trigger_time'))
                    
                    try:
                        record = mn_AlertAutoRecoveryHistory.objects.filter(
                            alert_name=alert_name,
                            alert_instance=alert_instance,
                            trigger_time=trigger_time
                        ).latest('created_at')
                    except mn_AlertAutoRecoveryHistory.DoesNotExist:
                        logger.error("AlertHistoryWriter: record not found for update: %s/%s" % (alert_name, alert_instance))
                        continue
                    
                    if action == 'update_started':
                        record.status = data['status']
                        record.start_time = data['start_time']
                    
                    elif action == 'update_completed':
                        record.status = data['status']
                        record.end_time = data['end_time']
                        if data.get('execution_result'):
                            record.execution_result = data['execution_result']
                        if data.get('error_message'):
                            record.error_message = data['error_message']
                        if data.get('duration_seconds'):
                            record.duration_seconds = data['duration_seconds']
                        elif record.start_time:
                            delta = data['end_time'] - record.start_time
                            record.duration_seconds = int(delta.total_seconds())
                    
                    elif action == 'update_skipped':
                        record.status = data['status']
                        if data.get('error_message'):
                            record.error_message = data['error_message']
                    
                    record.save()
                    updated_count += 1
                    
                except Exception as e:
                    logger.error("AlertHistoryWriter: update record error: %s" % str(e))
            
            if updated_count > 0:
                logger.error("AlertHistoryWriter: flushed %d update records" % updated_count)
        except Exception as e:
            logger.error("AlertHistoryWriter: flush_update_batch error: %s" % str(e))


_history_writer = None

def get_alert_history_writer():
    global _history_writer
    if _history_writer is None:
        _history_writer = AlertHistoryWriter()
        _history_writer.start()
    return _history_writer

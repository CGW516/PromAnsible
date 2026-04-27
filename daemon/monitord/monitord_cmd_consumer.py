# -*- coding: utf-8 -*-
from zmqWrapper import *
import multiprocessing, memcache
import zmq, json, os, pexpect, time, sys
from datetime import datetime
from monitorLog import *
logger = getMonitorLogger()

redirect_str = " 2>&1 | tee -a /storage/log/task.log"

try:
    import django
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'monitor.settings')
    django.setup()
    DJANGO_AVAILABLE = True
except Exception as e:
    logger.error("Django not available in monitord: %s" % str(e))
    DJANGO_AVAILABLE = False


def _parse_datetime(dt_value):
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


def update_alert_history_started(alert_name, alert_instance, trigger_time):
    if not DJANGO_AVAILABLE:
        return
    try:
        from portal.models import mn_AlertAutoRecoveryHistory
        try:
            record = mn_AlertAutoRecoveryHistory.objects.filter(
                alert_name=alert_name,
                alert_instance=alert_instance,
                trigger_time=_parse_datetime(trigger_time)
            ).latest('created_at')
            record.status = mn_AlertAutoRecoveryHistory.STATUS_RUNNING
            record.start_time = datetime.now()
            record.save()
            logger.error("Updated alert history started: %s/%s" % (alert_name, alert_instance))
        except mn_AlertAutoRecoveryHistory.DoesNotExist:
            logger.error("Alert history record not found for update: %s/%s" % (alert_name, alert_instance))
    except Exception as e:
        logger.error("Failed to update alert history started: %s" % str(e))


def update_alert_history_completed(alert_name, alert_instance, trigger_time, success=True, result_log=None, error_msg=None):
    if not DJANGO_AVAILABLE:
        return
    try:
        from portal.models import mn_AlertAutoRecoveryHistory
        try:
            record = mn_AlertAutoRecoveryHistory.objects.filter(
                alert_name=alert_name,
                alert_instance=alert_instance,
                trigger_time=_parse_datetime(trigger_time)
            ).latest('created_at')
            record.status = mn_AlertAutoRecoveryHistory.STATUS_SUCCESS if success else mn_AlertAutoRecoveryHistory.STATUS_FAILED
            record.end_time = datetime.now()
            if result_log:
                record.execution_result = result_log
            if error_msg:
                record.error_message = error_msg
            if record.start_time:
                delta = datetime.now() - record.start_time
                record.duration_seconds = int(delta.total_seconds())
            record.save()
            logger.error("Updated alert history completed: %s/%s, success=%s" % (alert_name, alert_instance, success))
        except mn_AlertAutoRecoveryHistory.DoesNotExist:
            logger.error("Alert history record not found for update: %s/%s" % (alert_name, alert_instance))
    except Exception as e:
        logger.error("Failed to update alert history completed: %s" % str(e))

class monitord_cmdConsumer():
    def __init__(self, port=MONITORD_CMD_QUEUE_PORT):
        logger.error("zmq: monitord_cmdConsumer start running")
        self.context = zmq.Context()
        self.socket = self.context.socket(zmq.REP)
        self.socket.bind("tcp://*:%s" % port)

    def cmdHandle(self, body):
        logger.error('zmq: clc get msg body = %s' % body)
        try:
            message = json.loads(body)
            if message.has_key('type') and message['type'] in  cmd_handlers and cmd_handlers[message['type']] != None:
                logger.error("zmq: monitord_cmdConsumer get cmd = %s" %  body)
                cmd_handlers[message['type']](message)
            else:
                logger.error("zmq: monitord_cmdConsumer get unknown cmd : %s", body)
        except Exception as e:
            logger.error("zmq: monitord_cmdConsumer exception = %s", str(e))

    def run(self):
        while True:
            msg = self.socket.recv()
            self.socket.send('OK')
            self.cmdHandle(msg)
#
#  ansible-playbook
#    -i ./geninventory.py
#    playbook/routine/routinehandler.yml
#    -u luhya
#    -kK
#    --extra-vars "myhost=192.168.56.103 myrole=install-node-exporter"
class routine_handle_process(multiprocessing.Process):
    def __init__(self, msg):
        multiprocessing.Process.__init__(self)
        self.msg = msg

    def run_once_by_pexpect(self, cmd, password):
        os.system("echo '" + self.msg["before_prompt"].encode("UTF-8") + "' >> /storage/log/task.log")
        child = pexpect.spawn('/bin/bash', ['-c', cmd])
        child.expect('SSH password:')
        child.sendline(password)
        child.expect("SUDO password")
        child.sendline(password)

        while 1:
            time.sleep(3)
            if child.isalive():
                continue
            else:
                os.system("echo '" + self.msg["after_prompt"].encode("UTF-8") + "' >> /storage/log/task.log")
                break

    def run_once(self, cmd):
        os.system(cmd)

    def run(self):
        if self.msg['group'].lower().find("win") == 0:
            # this is a windows target
            self.fwin = True
            cmd = 'ansible-playbook -c winrm -i %s %s -u %s -kK -e \'{"myhost": %s, "myrole": %s, "ansible_port": 5986, "ansible_winrm_transport": "plaintext", "ansible_winrm_server_cert_validation": "ignore"}\''
            yml = self.msg['src_path'] + "/playbook/routine/routinehandler-win.yml"
        else:
            # this is a linux target
            cmd = 'ansible-playbook -i %s %s -u %s -kK --extra-vars "myhost=%s myrole=%s"'
            yml = self.msg['src_path'] + "/playbook/routine/routinehandler.yml"

        if self.msg["host"] == "all":
            real_host = self.msg["group"]
        else:
            real_host = self.msg["host"]

        cmd = cmd % (self.msg["src_path"] + "/geninventory.py",
                     yml,
                     self.msg['username'],
                     real_host,
                     self.msg["role"]) + redirect_str
        logger.error("routine_handle_process: cmd = %s" % cmd)
        self.run_once_by_pexpect(cmd, self.msg['password'])

class alert_handle_process(multiprocessing.Process):
    def __init__(self, msg):
        multiprocessing.Process.__init__(self)
        self.msg = msg
        self.execution_results = []

    def run_once_by_pexpect(self, cmd, password):
        os.system("echo '" + self.msg["before_prompt"].encode("UTF-8") + "' >> /storage/log/task.log")
        result_output = []
        success = True
        try:
            child = pexpect.spawn('/bin/bash', ['-c', cmd])
            child.expect('SSH password:')
            child.sendline(password)
            child.expect("SUDO password")
            child.sendline(password)
            
            while child.isalive():
                try:
                    child.expect(pexpect.EOF, timeout=3)
                except pexpect.TIMEOUT:
                    continue
                except:
                    break
            
            if child.before:
                try:
                    output = child.before.decode('utf-8', errors='ignore')
                    result_output.append(output)
                except:
                    pass
            
            child.close()
            if child.exitstatus != 0:
                success = False
            
            os.system("echo '" + self.msg["after_prompt"].encode("UTF-8") + "' >> /storage/log/task.log")
        except Exception as e:
            logger.error("alert_handle_process run_once_by_pexpect error: %s" % str(e))
            success = False
            result_output.append("Error: %s" % str(e))
        
        return success, '\n'.join(result_output)

    def run(self):
        alert_name = self.msg.get('alert_name')
        trigger_times = self.msg.get('trigger_times', {})
        hosts = self.msg.get('hosts', [])
        
        if self.msg['group'].lower().find("win") == 0:
            # this is a windows target
            cmd = 'ansible-playbook -c winrm -i %s %s -u %s -kK -e \'{"myhost": %s, "myrole": %s, "ansible_port": 5986, "ansible_winrm_transport": "plaintext", "ansible_winrm_server_cert_validation": "ignore"}\''
            yml = self.msg['src_path'] + "/playbook/alert/alerthandler-win.yml",
        else:
            # this is a linux target
            cmd = 'ansible-playbook -i %s %s -u %s -kK --extra-vars "myhost=%s myrole=%s"'
            yml = self.msg['src_path'] + "/playbook/alert/alerthandler.yml",

        if self.msg.get("host") == "all":
            real_host = self.msg["group"]
        else:
            real_host = self.msg.get("host", hosts[0] if hosts else "")

        roles = self.msg['roles']
        all_success = True
        all_results = []
        
        for host in hosts:
            trigger_time = trigger_times.get(host, '')
            if alert_name:
                update_alert_history_started(alert_name, host, trigger_time)
        
        for r in roles:
            cmd_str = cmd % (self.msg["src_path"] + "/geninventory.py",
                         yml,
                         self.msg['username'],
                         real_host,
                         r) + redirect_str
            logger.error("alert_handle_process: cmd = %s" % cmd_str)
            
            success, result = self.run_once_by_pexpect(cmd_str, self.msg['password'])
            all_results.append("Role: %s\n%s" % (r, result))
            
            if not success:
                all_success = False
        
        combined_result = '\n\n---\n\n'.join(all_results)
        
        for host in hosts:
            trigger_time = trigger_times.get(host, '')
            if alert_name:
                update_alert_history_completed(
                    alert_name, 
                    host, 
                    trigger_time,
                    success=all_success,
                    result_log=combined_result[:4000] if combined_result else None
                )

class command_handle_process(multiprocessing.Process):
    def __init__(self, msg):
        multiprocessing.Process.__init__(self)
        self.msg = msg

    def run(self):
        os.system("echo '" + self.msg["before_prompt"].encode("UTF-8") + "' >> /storage/log/task.log")
        os.system(self.msg['cmd'] + redirect_str)
        os.system("echo '" + self.msg["after_prompt"].encode("UTF-8")  + "' >> /storage/log/task.log")

def command_handle(msg):
    worker = command_handle_process(msg)
    worker.start()

def routine_handle(msg):
    worker = routine_handle_process(msg)
    worker.start()

def alert_handle(msg):
    worker = alert_handle_process(msg)
    worker.start()

cmd_handlers = {
    'routine'         : routine_handle,
    'alert'           : alert_handle,
    'command'         : command_handle,
}

def main():
    consumer = monitord_cmdConsumer()
    consumer.run()

if __name__ == '__main__':
    main()
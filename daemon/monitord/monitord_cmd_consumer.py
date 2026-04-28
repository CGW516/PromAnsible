# -*- coding: utf-8 -*-
from zmqWrapper import *
import multiprocessing, memcache
import zmq, json, os, pexpect, time, sys
from datetime import datetime
from monitorLog import *
logger = getMonitorLogger()

redirect_str = " 2>&1 | tee -a /storage/log/task.log"

ALERT_HISTORY_RESULT_PORT = 9998
ALERT_HISTORY_FALLBACK_LOG = '/storage/log/alert_history_fallback.log'


def write_to_fallback_log(result_dict):
    try:
        log_dir = os.path.dirname(ALERT_HISTORY_FALLBACK_LOG)
        if not os.path.exists(log_dir):
            os.makedirs(log_dir)
        
        log_entry = {
            'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f'),
            'data': result_dict
        }
        
        with open(ALERT_HISTORY_FALLBACK_LOG, 'a') as f:
            f.write(json.dumps(log_entry) + '\n')
            f.flush()
        
        logger.error("write_to_fallback_log: written entry for fingerprint=%s" % result_dict.get('fingerprint', 'unknown'))
        return True
    except Exception as e:
        logger.error("write_to_fallback_log error: %s" % str(e))
        return False


def send_alert_history_result(result_dict):
    zmq_success = False
    try:
        context = zmq.Context()
        socket = context.socket(zmq.PUSH)
        socket.setsockopt(zmq.SNDTIMEO, 5000)
        socket.connect("tcp://127.0.0.1:%s" % ALERT_HISTORY_RESULT_PORT)
        socket.send(json.dumps(result_dict))
        socket.close()
        context.term()
        zmq_success = True
        logger.error("send_alert_history_result: ZMQ sent for fingerprint=%s" % result_dict.get('fingerprint', 'unknown'))
    except Exception as e:
        logger.error("send_alert_history_result ZMQ error: %s, will write to fallback log" % str(e))
    
    if not zmq_success:
        write_to_fallback_log(result_dict)
    else:
        write_to_fallback_log(result_dict)
    
    return zmq_success


def send_alert_started(fingerprint, alert_name, alert_instance):
    result_dict = {
        'action': 'started',
        'fingerprint': fingerprint,
        'alert_name': alert_name,
        'alert_instance': alert_instance,
        'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
    }
    send_alert_history_result(result_dict)


def send_alert_completed(fingerprint, alert_name, alert_instance, success=True, execution_result=None, error_message=None, duration_seconds=None):
    result_dict = {
        'action': 'completed',
        'fingerprint': fingerprint,
        'alert_name': alert_name,
        'alert_instance': alert_instance,
        'success': success,
        'execution_result': execution_result[:4000] if execution_result else None,
        'error_message': error_message[:4000] if error_message else None,
        'duration_seconds': duration_seconds,
        'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
    }
    send_alert_history_result(result_dict)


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
            self.fwin = True
            cmd = 'ansible-playbook -c winrm -i %s %s -u %s -kK -e \'{"myhost": %s, "myrole": %s, "ansible_port": 5986, "ansible_winrm_transport": "plaintext", "ansible_winrm_server_cert_validation": "ignore"}\''
            yml = self.msg['src_path'] + "/playbook/routine/routinehandler-win.yml"
        else:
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
        fingerprints = self.msg.get('fingerprints', {})
        hosts = self.msg.get('hosts', [])
        
        if self.msg['group'].lower().find("win") == 0:
            cmd = 'ansible-playbook -c winrm -i %s %s -u %s -kK -e \'{"myhost": %s, "myrole": %s, "ansible_port": 5986, "ansible_winrm_transport": "plaintext", "ansible_winrm_server_cert_validation": "ignore"}\''
            yml = self.msg['src_path'] + "/playbook/alert/alerthandler-win.yml",
        else:
            cmd = 'ansible-playbook -i %s %s -u %s -kK --extra-vars "myhost=%s myrole=%s"'
            yml = self.msg['src_path'] + "/playbook/alert/alerthandler.yml",

        if self.msg.get("host") == "all":
            real_host = self.msg["group"]
        else:
            real_host = self.msg.get("host", hosts[0] if hosts else "")

        roles = self.msg['roles']
        all_success = True
        all_results = []
        start_time = datetime.now()
        
        for host in hosts:
            fingerprint = fingerprints.get(host, '')
            if alert_name and fingerprint:
                send_alert_started(fingerprint, alert_name, host)
        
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
        end_time = datetime.now()
        duration_seconds = int((end_time - start_time).total_seconds())
        
        for host in hosts:
            fingerprint = fingerprints.get(host, '')
            if alert_name and fingerprint:
                send_alert_completed(
                    fingerprint=fingerprint,
                    alert_name=alert_name,
                    alert_instance=host,
                    success=all_success,
                    execution_result=combined_result,
                    duration_seconds=duration_seconds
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

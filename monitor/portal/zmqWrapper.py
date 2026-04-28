import zmq
import json

from monitorLog import *

logger = getMonitorLogger()

MONITORD_CMD_QUEUE_PORT = 9997
ALERT_HISTORY_RESULT_PORT = 9998

def zmq_send(ip, msg, port):
    context = zmq.Context()
    socket = context.socket(zmq.REQ)
    socket.connect("tcp://%s:%s" % (ip,port))

    socket.send(msg)
    message = socket.recv()
    logger.error("zmq_send result = %s" % message)

def zmq_send_result(ip, msg_dict, port=ALERT_HISTORY_RESULT_PORT):
    try:
        context = zmq.Context()
        socket = context.socket(zmq.PUSH)
        socket.connect("tcp://%s:%s" % (ip, port))
        socket.send(json.dumps(msg_dict))
        socket.close()
        context.term()
        logger.error("zmq_send_result: sent result message")
        return True
    except Exception as e:
        logger.error("zmq_send_result error: %s" % str(e))
        return False

def zmq_recv():
    pass
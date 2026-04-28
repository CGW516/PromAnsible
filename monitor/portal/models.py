# -*- coding: utf-8 -*-
from __future__ import unicode_literals

from django.db import models

# Create your models here.
# system parameters
class mn_DeviceType(models.Model):
    type_name = models.CharField(max_length=30)

class mn_ServerGroup(models.Model):
    group_name = models.CharField(max_length=30)
    listen_port= models.IntegerField(default=9100)

class mn_OSTypes(models.Model):
    # Windows:  Windows XP, Windows 7, Windows 2003, Windows 2008, Windows 2012
    # Linux:    Ubuntu, Ubuntu_64, redhat, centos, etc
    ostype     = models.CharField(max_length=30)

# network device
class mn_NetDevices(models.Model):
    device_type = models.CharField(max_length=30)
    device_ip   = models.CharField(max_length=30)
    device_mac  = models.CharField(max_length=30)

    memo    = models.CharField(max_length=300, default="please add some description here")

# computing servers
class mn_Servers(models.Model):
    sip     = models.CharField(max_length=30)
    smac    = models.CharField(max_length=30)
    sostype = models.CharField(max_length=30)
    smodel  = models.CharField(max_length=100)

    sgroup1 = models.CharField(max_length=50)
    sgroup2 = models.CharField(max_length=50)
    sgroup3 = models.CharField(max_length=50)
    sgroup4 = models.CharField(max_length=50)

    sadmin  = models.CharField(max_length=30)
    spasswd = models.CharField(max_length=30)

    memo    = models.CharField(max_length=300, default="please add some description here")

# enterprise wechat
class mn_Enterprise_wechat(models.Model):
    corp_id    = models.CharField(max_length=100)
    app_secret = models.CharField(max_length=100)
    app_id     = models.IntegerField(default=0)
    # alert message to these user ids, a json list
    user_ids   = models.CharField(max_length=300)

# ansible parameters
class mn_Ansible_git_para(models.Model):
    git_url    = models.CharField(max_length=300)
    git_pubkey = models.CharField(max_length=300)
    git_prvkey = models.CharField(max_length=300)

class mn_Ansible_action(models.Model):
    # action_name is the playbook roles
    action_name = models.CharField(max_length=30)
    action_desc = models.CharField(max_length=300)

class mn_alert2action(models.Model):
    alert_name = models.CharField(max_length=30)
    # actions'name is a json list
    alert_actions = models.CharField(max_length=300)

class mn_routine_op_history(models.Model):
    action_name  = models.CharField(max_length=30)
    group_name   = models.CharField(max_length=100)
    target_name  = models.CharField(max_length=100)
    invoke_times = models.IntegerField(default=0)

class mn_routine_crob_job(models.Model):
    action_name = models.CharField(max_length=30)
    target_name = models.CharField(max_length=100)
    cron_paras  = models.CharField(max_length=100)

class mn_AlertAutoRecoveryHistory(models.Model):
    STATUS_PENDING = 'pending'
    STATUS_RUNNING = 'running'
    STATUS_SUCCESS = 'success'
    STATUS_FAILED = 'failed'
    STATUS_SKIPPED = 'skipped'

    STATUS_CHOICES = (
        (STATUS_PENDING, '待执行'),
        (STATUS_RUNNING, '执行中'),
        (STATUS_SUCCESS, '成功'),
        (STATUS_FAILED, '失败'),
        (STATUS_SKIPPED, '已跳过'),
    )

    alert_fingerprint = models.CharField(max_length=128, unique=True, help_text='告警唯一标识(fingerprint)')
    alert_name = models.CharField(max_length=100, help_text='告警名称')
    alert_instance = models.CharField(max_length=100, help_text='告警实例（目标主机）')
    alert_status = models.CharField(max_length=20, default='firing', help_text='告警状态：firing/resolved')
    trigger_time = models.DateTimeField(help_text='告警触发时间')
    
    executed_roles = models.CharField(max_length=500, blank=True, null=True, help_text='执行的Ansible角色列表(JSON)')
    target_hosts = models.CharField(max_length=500, blank=True, null=True, help_text='目标主机列表(JSON)')
    
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING, help_text='执行状态')
    start_time = models.DateTimeField(blank=True, null=True, help_text='执行开始时间')
    end_time = models.DateTimeField(blank=True, null=True, help_text='执行结束时间')
    duration_seconds = models.IntegerField(blank=True, null=True, help_text='执行耗时(秒)')
    
    execution_result = models.TextField(blank=True, null=True, help_text='执行结果日志')
    error_message = models.TextField(blank=True, null=True, help_text='错误信息')
    
    created_at = models.DateTimeField(auto_now_add=True, help_text='记录创建时间')
    updated_at = models.DateTimeField(auto_now=True, help_text='记录更新时间')

    class Meta:
        db_table = 'mn_alert_auto_recovery_history'
        ordering = ['-created_at']
        verbose_name = '告警自愈历史'
        verbose_name_plural = '告警自愈历史'
        index_together = [
            ['alert_name', 'alert_instance'],
            ['status'],
            ['created_at'],
        ]

    def __unicode__(self):
        return '%s - %s' % (self.alert_name, self.alert_instance)

#!/usr/bin/env bash
# No Asterisk in the lab => nobody can really log into the agent screen.
# This inserts SYNTHETIC rows into vicidial_live_agents (what the agent screen
# would create) so logged_in_agents / agent_status / the Agent API / the
# realtime report have something to act on. Usage: fake_live_agents.sh [clear]
set -e
source "${VICI_LAB_HOME:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}/credentials.env"
Q="DELETE FROM vicidial_live_agents WHERE user IN ('$VICI_LAB_AGENT_USER','labagent2');"
if [ "${1:-}" != clear ]; then
sudo mariadb asterisk -e "INSERT IGNORE INTO vicidial_users (user,pass,full_name,user_level,user_group,active) VALUES ('labagent2','x$RANDOM$RANDOM','Lab Agent Two','1','ADMIN','Y');"
sudo mariadb asterisk -e "UPDATE vicidial_users SET agentcall_manual='1' WHERE user IN ('$VICI_LAB_AGENT_USER','labagent2');"   # Agent API external_dial needs manual-dial rights
Q="$Q
INSERT INTO vicidial_live_agents (user,server_ip,conf_exten,extension,status,lead_id,campaign_id,calls_today,last_call_time,last_call_finish,last_state_change,user_level,random_id,outbound_autodial,manager_ingroup_set,on_hook_agent,ring_callerid,last_inbound_call_time,last_inbound_call_finish,external_pause,external_dial,external_hangup,external_status)
VALUES ('$VICI_LAB_AGENT_USER','127.0.0.1','8600051','SIP/labphone1','READY',0,'LABCAMP',3,NOW(),NOW(),NOW()-INTERVAL 45 SECOND,1,12345678,'Y','N','N','',NOW(),NOW(),'','','',''),
       ('labagent2','127.0.0.1','8600052','SIP/labphone2','PAUSED',0,'LABCAMP',1,NOW(),NOW(),NOW()-INTERVAL 20 MINUTE,1,22345678,'Y','N','N','',NOW(),NOW(),'','','','');"
fi
sudo mariadb asterisk -e "$Q"
sudo mariadb asterisk -e "SELECT user,status,campaign_id,external_pause FROM vicidial_live_agents"

#!/usr/bin/env bash
# Lab users/settings (SQL). Synthetic data only. Called by setup.sh on a fresh DB.
set -euo pipefail
LAB="${VICI_LAB_HOME:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
source "$LAB/credentials.env"
PERMS="delete_users delete_user_groups delete_lists delete_campaigns delete_ingroups delete_remote_agents load_leads
campaign_detail ast_admin_access ast_delete_phones delete_scripts delete_filters alter_agent_interface_options
delete_call_times modify_call_times modify_users modify_campaigns modify_lists modify_scripts modify_filters
modify_ingroups modify_usergroups modify_remoteagents modify_servers view_reports vdc_agent_api_access
modify_inbound_dids delete_inbound_dids download_lists export_reports delete_from_dnc custom_fields_modify
modify_same_user_level alter_admin_interface_options callcard_admin"
SETS=""
for p in $PERMS; do
  if sudo mariadb -N asterisk -e "SHOW COLUMNS FROM vicidial_users LIKE '$p'" | grep -q .; then SETS="$SETS,$p='1'"; fi
done
sudo mariadb asterisk <<SQL
-- single local "server"
UPDATE servers SET server_ip='127.0.0.1', server_id='LAB1', server_description='Local lab (no Asterisk)';
UPDATE server_updater SET server_ip='127.0.0.1';
UPDATE conferences SET server_ip='127.0.0.1';
UPDATE vicidial_conferences SET server_ip='127.0.0.1';
UPDATE phones SET server_ip='127.0.0.1';
UPDATE system_settings SET first_login_trigger='N', allow_custom_dialplan='0';
-- admin + API user (API user = copy of admin with its own password)
UPDATE vicidial_users SET pass='$VICI_LAB_ADMIN_PASS', user_level='9', modify_leads='1',change_agent_campaign='1' $SETS WHERE user='$VICI_LAB_ADMIN_USER';
DELETE FROM vicidial_users WHERE user IN ('$VICI_LAB_USER','$VICI_LAB_AGENT_USER');
SELECT MAX(user_id)+1 INTO @nid FROM vicidial_users;
CREATE TEMPORARY TABLE tu AS SELECT * FROM vicidial_users WHERE user='$VICI_LAB_ADMIN_USER';
UPDATE tu SET user_id=@nid, user='$VICI_LAB_USER', pass='$VICI_LAB_PASS', full_name='Lab API User';
INSERT INTO vicidial_users SELECT * FROM tu;
INSERT INTO vicidial_users (user,pass,full_name,user_level,user_group,active) VALUES ('$VICI_LAB_AGENT_USER','$VICI_LAB_AGENT_PASS','Lab Agent One','1','ADMIN','Y');
SQL
echo "seed: users + settings done"

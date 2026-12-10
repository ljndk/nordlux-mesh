"""Constantes de l'intégration Nordlux Smart (Bluetooth Mesh local)."""
DOMAIN = "nordlux_mesh"

CONF_NETKEY = "netkey"
CONF_APPKEY = "appkey"
CONF_IV_INDEX = "iv_index"
CONF_SRC = "source_address"
CONF_PROXIES = "proxies"
CONF_DEVICES = "devices"
# Informations par ampoule, indexées par « 0xNNNN » : source (cloud / ha), mac, beacon, version, pièce.
CONF_META = "meta"
# Assistant « compte Nordlux » : choix de la maison (identifiants enregistrés seulement pour le firmware).
CONF_HOUSE = "house"

# Adresse source propre à Home Assistant (le script PC utilise 0x7F01) : chaque émetteur
# doit avoir sa propre adresse, car l'anti-rejeu des nœuds suit le SEQ par adresse source.
DEFAULT_SRC = 0x7F10
# Déconnexion du proxy après N s d'inactivité (les proxys ESPHome ont peu de connexions).
# 0 = keep the link open permanently, like the Nordlux app: commands go out instantly instead of
# reconnecting first (fine with a local Bluetooth adapter; set 30 again for a busy ESPHome proxy).
IDLE_DISCONNECT_S = 0
# With a permanent link: how often to check that it is still open (and reopen it in the background).
KEEPALIVE_S = 20
# Light commands issued within this window are sent together (all lights of a group at once).
BATCH_WINDOW_S = 0.02
# Send identical commands for every bulb once to the house group 0xC000 (like the app), so all bulbs
# change at the same instant. The bulbs carry out group messages but do not answer them (test_group,
# 10/12/2026), so each bulb is then asked for its status by its own address and sent the command again
# if it missed it. Sent one message per bulb instead, the proxy relays them about 0.3 s apart.
USE_HOUSE_GROUP = True
# Light effects: a status request to one bulb every EFFECT_PROBE_S; the link is reopened when nothing has been
# heard from any bulb for EFFECT_DEAD_S.
EFFECT_PROBE_S = 1.0
EFFECT_DEAD_S = 3.0
# Le SEQ est réservé par blocs : on enregistre la borne haute avant de l'atteindre, et on
# repart de cette borne au démarrage, pour ne jamais réutiliser un SEQ après un redémarrage.
SEQ_BLOCK = 64
# Lecture de l'état réel des ampoules (Light CTL Get) : intervalle, et délai après le démarrage
# (laisse le temps aux proxys Bluetooth d'être découverts). Chaque lecture ouvre une connexion au proxy.
STATE_POLL_S = 120
FIRST_POLL_DELAY_S = 20
# Alerte (Réparations) après N lectures consécutives sans réponse (ampoule) ou en échec (aucun proxy).
UNRESPONSIVE_AFTER = 3
# Firmware : vérification auprès du compte Nordlux (identifiants enregistrés dans l'entrée).
FIRMWARE_CHECK_HOURS = 24
FIRST_FIRMWARE_CHECK_S = 60
STORAGE_VERSION = 1

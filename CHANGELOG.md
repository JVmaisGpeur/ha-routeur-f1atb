# Changelog

## 1.2.5 – arrêt forcé oublié au redémarrage / forced stop forgotten on restart
- **Correction** : après un redémarrage de Home Assistant, un arrêt forcé posé par l'intégration (mode « Arrêt » ou pilote externe) n'était pas annulé quand le mode solaire revenait : le chauffe-eau ne prenait pas le surplus pendant 30 minutes au plus. L'intégration retient maintenant l'ordre qu'elle a donné au routeur et l'annule aussitôt. Un forçage lancé depuis la page du routeur n'est pas touché. / After a Home Assistant restart, a forced stop set by the integration was not cancelled when solar mode came back, so the water heater ignored the surplus for up to 30 minutes. The order given to the router is now remembered and cancelled at once; a forcing started from the router's own page is left alone.

## 1.2.4 – nettoyage / clean removal
- **Suppression d'un routeur** : ses données enregistrées, ses messages dans Réparations et ses notifications sont effacés avec ses entités. Une mise à jour ou un redémarrage garde tout ; les réglages du routeur ne changent pas. / Deleting a router also erases its stored data, Repairs messages and notifications; updates and restarts keep everything.
- **Correction** : la carte est rechargée par le navigateur à chaque nouvelle version ; l'ancienne pouvait rester affichée. / The browser now reloads the card with each new version; the old one could stay displayed.

## 1.2.3 – textes neutres / neutral texts
- Les textes de la carte, des options et du README ne nomment plus d'autre intégration : ils parlent d'un « pilote externe » (automatisation ou pilote d'énergie). Aucun changement de comportement. / Card, options and README texts no longer name another integration; they speak of an “external controller”. No behaviour change.
- Les tests utilisent une adresse réseau inventée. / Tests use an invented network address.

## 1.2.2 – SEE
- « Chef d'orchestre énergie » s'appelle maintenant **SEE – Superviseur d'énergie électrique** : textes de la carte, des options et du README mis à jour. Aucun changement de comportement ; l'ancien nom reste accepté comme pilote. / “Chef d'orchestre énergie” is now called **SEE – Supervisor for Electrical Energy**: card, options and README texts updated. No behaviour change.

## 1.2.1 – compatibilité Home Assistant 2026.12 / Home Assistant 2026.12 compatibility
- **Compatibilité** : plus d'avertissement sur `async_get_device` dans le journal de Home Assistant 2026.12. Le routeur est retrouvé parmi les appareils de sa propre entrée de configuration (les identifiants d'appareil ne sont plus uniques d'une entrée à l'autre). Sans ce correctif, les événements du routeur auraient perdu leur `device_id` avec Home Assistant 2027.8. Aucun changement de comportement. / No more `async_get_device` deprecation warning on Home Assistant 2026.12 (removal in 2027.8); the device is looked up among its own config entry's devices; no behaviour change.
- Le test de compatibilité signale désormais tout appel à `async_get_device`. / The compatibility test now flags any `async_get_device` call.

## 1.2.0 – hygiène du ballon / water heater hygiene
- **Hygiène du ballon** (fonction autonome, avec ou sans Chef d'orchestre) : minimum quotidien (55 °C par défaut, 50 à 60 °C) tenu 10 min d'une heure limite à la suivante, soleil compris ; sinon rattrapage en heures creuses, au plus tard à l'heure calculée d'après le volume et la puissance, jamais au prix fort automatiquement. Il passe avant un arrêt externe, jamais avant la sécurité, le thermostat ni le mode « Arrêt ». L'intégration aide à tenir des températures ; elle ne garantit pas l'absence de bactéries. / Daily hygiene minimum with off-peak catch-up, never automatically at peak price.
- **Nouvelles entités** : capteur « Hygiène du ballon » (`ok`, `due`, `heating`, `missed`, `unknown`, `off`, registre de 90 jours), capteur binaire « Hygiène à faire », bouton « Chauffer maintenant ». Événement `f1atb_routeur_hygiene_missed`, une fois par jour au plus. / New hygiene sensor, binary sensor, “Heat now” button and event.
- **Sonde muette ou figée** : état inconnu, alerte, rien n'est forcé à l'aveugle et un arrêt externe est levé. **Thermostat coupé avant la cible** : alerte, sans insister. / Silent or frozen probe and thermostat cut-off are detected.
- **Retour d'absence** (plus de 7 jours en « Arrêt » ou ballon froid) : montée à 60 °C pendant 60 min, rappel des robinets, avertissement de brûlure sans mitigeur. / 60 °C rise after an absence.
- **Ballon chaud avec hystérésis** : « Ballon chaud » reste vrai jusqu'à consigne − hystérésis (3 °C par défaut), mémorisé au redémarrage ; fini les petits coups de chauffe quand l'eau oscille autour de la consigne. Sans hystérésis tant que l'hygiène est à faire ; une chauffe demandée va toujours jusqu'à la vraie consigne. / Hot-tank flag with hysteresis.
- **Cible solaire** : le surplus n'est plus envoyé au ballon au-delà de la cible solaire (55 °C sans mitigeur, davantage avec), reprise sous cible − hystérésis. **Changement de comportement** : jusqu'ici le ballon montait au soleil jusqu'à la coupure du thermostat. / Solar target: surplus routing stops at the solar target (behaviour change).
- **Réglages « Ballon et hygiène »** (Configurer) : volume, position de la sonde, thermostat, mitigeur, minimum quotidien, cible solaire ; une cible au-delà de la sécurité ou du thermostat moins 3 °C est refusée. Réparation si le planning du routeur ne couvre pas le minimum en heures creuses (l'intégration n'écrit jamais le planning). / New options step and planning repair.
- **Carte** : bloc « Ballon et hygiène » et bouton **i** sur chaque bloc. / Card: hygiene block and an “i” button on every block.
- Tests de l'hygiène, de la carte et de la logique lancés à chaque envoi (CI). / Tests now run in CI.

## 1.1.3 – compatibilité Home Assistant 2026.12 / Home Assistant 2026.12 compatibility
- **Compatibilité** : plus d'avertissement « Detected that custom integration 'f1atb_routeur'… » dans le journal de Home Assistant 2026.12. La fiche de l'appareil (version du micrologiciel, adresse MAC) est créée d'un seul tenant, et les actions retrouvent le routeur par l'entrée unique de l'appareil (`config_entry_id`). Sans ce correctif, l'intégration aurait cessé de fonctionner avec Home Assistant 2027.10. Aucun changement de comportement. / No more deprecation warnings on Home Assistant 2026.12 (would have stopped working in 2027.10); no behaviour change.
- Un test vérifie qu'aucun de ces usages obsolètes ne revient. / A test guards against these deprecated uses.

## 1.1.2 – recherche réseau / network search
- **Correction** : un routeur choisi dans la recherche (ou par son adresse) était refusé avec « déjà en cours de configuration » quand Home Assistant l'avait aussi proposé dans « Découverts ». Le choix de l'utilisateur passe maintenant en premier, et la proposition de « Découverts » disparaît une fois le routeur ajouté. / Fix: a router picked in the search was refused as "already in progress" when it was also waiting under "Discovered".

## 1.1.1 – recherche réseau / network search
- **Correction** : après la recherche, l'écran de choix des routeurs trouvés était refusé par Home Assistant (« 400 Bad Request »), de même que les écrans « sortie » et « sonde » quand le routeur en a plusieurs. / Fix: the router list, output and probe screens were rejected by Home Assistant (400 Bad Request).
- **Recherche réseau corrigée** : un routeur est maintenant reconnu à sa page d'état `/ajax_dataESP32` (16.xx et 17.xx) et non plus au texte de sa page d'accueil, avec des délais adaptés à un ESP32 lent à répondre. / Routers are now recognised by their `/ajax_dataESP32` status page, with longer timeouts.
- Si aucun nouveau routeur n'est trouvé, l'écran de saisie affiche le compte rendu de la recherche (réseau parcouru, serveurs web, routeurs déjà ajoutés). / Search report shown when no new router is found.

## 1.1.0 – retours d'essai / test feedback
- **Recherche sur le réseau** à l'installation : liste des routeurs F1ATB trouvés, choix de ceux à ajouter (les suivants passent par « Découverts »), saisie de l'adresse en secours. / Network search during setup, with a multi-select of the routers found.
- **Configuration simplifiée** : une question par écran, seulement celles utiles (sortie demandée seulement s'il y en a plusieurs, sonde unique choisie d'office, consigne masquée sans sonde, heure limite = fin des heures creuses). Options en trois rubriques. / Simplified setup, one question per screen; options split in three sections.
- **Interrupteur « Piloter le routeur »** (`control_enabled`) : à l'arrêt, affichage seulement ; l'intégration annule une fois son forçage puis n'envoie plus rien, les services de commande sont refusés. / Display-only switch.
- **Capteur « État »** : ce que fait le chauffe-eau (solaire, attente de surplus, plage ON, rattrapage, marche forcée, arrêt, bloqué par un pilote, ballon chaud, sécurité…) avec ses détails en attributs. / New status sensor.
- **Raison** (`reason`) facultative dans `set_external_control` et `set_mode`, affichée sur la carte. / Optional reason shown on the card.
- **Nouvelle carte** : phrase d'état claire, interrupteur Piloter / Affichage seulement, 4 modes expliqués, « Chauffer maintenant », « Arrêter et revenir au planning », planning en clair, lien vers les réglages ; blocs `show_tiles`, `show_controls`, `show_planning`. Le bloc « Ballon d'eau chaude » est supprimé. / Redesigned card.
- 16.xx : un arrêt forcé est maintenant annulé (un appui On l'annule). / 16.xx forced-off can now be cancelled.
- Icône de l'intégration (`brand/`) pour la validation HACS. / Integration icon for HACS validation.

## 1.0.0 – première version / first release
- Détection automatique du firmware (17.xx JSON, 16.xx texte) ; lecture seule pour une version non vérifiée.
- Découverte DHCP (`RMS-ESP32-*`) et routeurs connus d'un routeur déjà ajouté, avec confirmation.
- Modes Arrêt, Solaire seul, Solaire + garantie, Marche forcée ; pilotage externe qui expire après 30 min.
- Forçages temporaires de 30 min uniquement, aucune écriture dans la configuration du routeur.
- Sonde, coupure du thermostat ou énergie pour « ballon chaud » ; puissance déclarée, compteur dédié ou calibration.
- « Ouverture si forcée » réglable depuis la carte en 17.xx (écrite seulement à la demande de l'utilisateur).
- Carte Lovelace bilingue (sans forme d'onde), diagnostics avec secrets masqués.

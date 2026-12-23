# Journal des versions de DecisionsAI

## Qu'est-ce que DecisionsAI ?

DecisionsAI est un centre de commande gratuit, open source et local d'abord pour vos outils d'IA, vos agents de code et votre travail sur ordinateur. Pilotez-le à la voix depuis votre bureau ou en direct depuis votre téléphone.

**Parler et voir** : Parlez à votre assistant flottant sur le bureau, dictez dans n'importe quelle application ou activez Basejump Live pour disposer d'un copilote d'écran en temps réel avec OCR local et superpositions à fort contraste.

**Construire et livrer** : Planifiez vos projets, gérez vos tickets et tableaux, exécutez vos agents de code côte à côte avec une mémoire locale partagée et des revues de diffs, ou montez des vidéos IA à 60 images par seconde dans Cutroom.

**Contrôler partout** : Associez Telegram pour afficher et contrôler votre ordinateur en direct via WebRTC, approuver les actions sensibles directement dans la conversation et orienter vos exécutions de code actives depuis votre téléphone.

### Bien démarrer

- [Installez DecisionsAI](https://github.com/tensology/decisionsai#install) et ouvrez l'Oracle flottant, Agents ou Développement.
- Connectez des modèles locaux, des fournisseurs cloud ou des harnais de code dans **Paramètres**.
- Maintenez `Option + Command` sur macOS pour parler à DecisionsAI, ou `Control + Command` pour dicter dans n'importe quelle application.
- Associez Telegram sous **Paramètres -> Avancé**, puis envoyez `remote` à votre bot pour prendre le contrôle en direct depuis votre mobile.

## [2.10.1] - 2026-12-23

### Nouvelles fonctionnalités
- **Basejump Live (copilote écran et voix en temps réel)** : Activez Basejump Live depuis le menu de l'Oracle pour bénéficier d'un copilote qui voit votre écran et échange avec vous en direct. L'OCR local sur l'Apple Neural Engine lit le texte à l'écran en moins de 5 ms, associé au ciblage via l'accessibilité macOS et à la vérification avant clic.
- **Curseur à anneau vert en arrière-plan, superpositions et routage vocal en direct** : Basejump Live utilise son propre curseur à anneau vert sans accaparer votre souris, dessine des superpositions à fort contraste et des diagrammes Mermaid en direct, ignore les images inactives pour réduire les coûts, gère des réflexes vocaux locaux, permet de changer de voix à chaud en direct et prononce un résumé du temps et du coût à l'arrêt.
- **Prise en charge multilingue (anglais, espagnol, français et arabe avec RTL)** : Ajout de l'internationalisation dans tout DecisionsAI (interface web, invites des agents et reconnaissance vocale), l'application Remote et le site web, y compris la mise en page arabe de droite à gauche et le basculement configurable des commandes Remote (`left`/`right`).
- **Classement LLM en direct, graphiques coût/qualité et catalogue Kie.ai** : Amélioration du classement avec des graphiques de Pareto coût/qualité, 4 graphiques comparatifs en direct, des guides « Meilleur par cas d'usage » et des choix par défaut plus pertinents (Parakeet v3 pour la voix, modèles dotés de vision pour le contrôle de l'ordinateur). Récupère dynamiquement l'ensemble des 272 modèles Kie.ai intégrés aux outils image et vidéo.
- **Initiative plus intelligente et recherche silencieuse en arrière-plan** : Ajout de la recherche silencieuse en arrière-plan et des mises à jour à l'arrivée dans Paramètres -> Initiative, déplacement du fil de l'assistant sous les contrôles de sécurité et ajout de mises en attente sur le scanner de travail afin que les éléments entrants patientent proprement pour relecture.
- **Onglet unifié Serveurs MCP et paramètres standardisés** : Déplacement des serveurs MCP dans leur propre onglet, réorganisation de Fournisseurs tiers et Outils d'agents, et standardisation des Paramètres, de MCP et des fenêtres de téléchargement Ollama sur la bibliothèque de composants partagée `DecisionsUI`.
- **Introduction de démarrage combinée avec préférence d'ignorance** : Assemblage des intros Tensology et DecisionsAI en un seul clip de démarrage doté d'un bouton de fermeture au survol demandant s'il faut continuer à lire l'intro la prochaine fois et enregistrant votre choix.

### Corrections
- **Isolation des fournisseurs et des modèles dans Paramètres -> LLMs** : Correction des listes de modèles qui débordaient entre fournisseurs, ajout de métadonnées exactes de modalités et de tarifs pour OpenAI, Anthropic, Groq, NVIDIA, Kilo et Gemini, conditionnement des outils média Kie.ai à la présence d'une clé active et empêchement des actualisations de réglages d'outils de détourner l'agent actif.
- **Complétude vocale Telegram et rechargement de Remote** : Correction de l'intégralité des réponses vocales Telegram et ajout d'un rechargement à chaud fiable pour l'application Remote.
- **Plantage de capture d'écran multi-moniteurs** : Correction d'un plantage d'initialisation Qt hors thread principal lors de la capture multi-écrans (`capture_all_screens`).
- **Flash d'affichage sur Calendrier et les vues hors chat** : Suppression du flash du compositeur de fil lors du premier affichage à l'ouverture de Calendrier et des autres vues Développement sans chat.
- **Fournisseurs tiers et logos des fournisseurs** : Correction de la gestion de la clé API Kilo et correction des logos Groq et Grok Build dans les Paramètres.

## [2.10.0] - 2026-12-16

### Nouvelles fonctionnalités
- **Installation allégée et reconnaissance vocale locale intégrée** : Réduction de l'installation par défaut aux paquets essentiels, avec packs complémentaires téléchargeables à la demande. Ajout d'une reconnaissance vocale locale sans clé API (Parakeet, Canary et Whisper) fonctionnant en privé sur votre machine.
- **Configuration guidée au premier lancement et diagnostics de santé** : Ajout d'un parcours d'accueil en 4 étapes qui détecte automatiquement les outils locaux et recommande dès le départ des modèles Ollama locaux gratuits. Ajout de `python -m distr.core.doctor` pour vérifier la voix, les modèles, les autorisations et la mémoire sans exposer de clés.
- **Réponse vocale plus rapide et gestion du bruit** : Les commandes vocales courantes réagissent désormais instantanément sans attendre le cloud. Le filtrage du bruit ambiant gère le bruit de fond constant, la transcription anticipée démarre pendant les pauses et l'appuyer-pour-parler préchauffe votre modèle à l'avance.
- **Sécurité bureau, masquage de confidentialité et arrêt instantané** : Ajout de contrôles de sécurité en couches avant les actions sensibles, masquage automatique des fenêtres privées lors de la capture d'écran et raccourci d'arrêt d'urgence par double Échap pour interrompre immédiatement toute exécution sur le bureau.
- **Mise à niveau du studio vidéo Cutroom** : Refonte de Cutroom pour le montage sur timeline à 60 images par seconde avec raccourcis `J`/`K`/`L`, formes d'onde, voix off, transcription automatique, export WYSIWYG avec sous-titres et équilibrage de volume, incrustations 3D Blender et montage vidéo assisté par agent.

### Corrections
- **Intégrations d'agents de code et CLI** : Amélioration de la compatibilité avec Pi, Codex, Hermes, OpenCode, Cline, Antigravity et Warp pour que les sessions démarrent proprement sans options cassées ni chemins manquants.
- **Mise à jour des modèles, de la vision, de la voix et du suivi des coûts** : Remplacement des valeurs par défaut retirées chez OpenAI, Anthropic, Gemini, Groq et OpenRouter. Correction des cas limites de streaming vision et voix (AssemblyAI, Fish Audio, KiloCode) et actualisation des grilles tarifaires des fournisseurs.

## [2.9.8] - 2026-12-05

### Ajouts
- **Carte Aperçu fixe, liste d'étapes en direct et découpage des tâches** : Remplacement de la bannière supérieure par une carte flottante Aperçu à droite (`Review +N -N`, Fichiers, Terminal, Plugins, Sous-agents, Tâches, Artefacts). Ajout d'une liste d'étapes en direct intégrée, reliée à `update_steps` et à la synchronisation de plan CLI.
- **Tiroir de visualisation des diffs dans le fil** : Cliquez sur n'importe quel fichier modifié dans le tableau de travail d'un fil ou dans la carte Aperçu pour ouvrir un panneau coulissant de diff avec vues Unifiée et Côte à côte, navigation entre fichiers et copie.
- **Éditeur de plan visuel style Photoshop** : Transformation de la modale Visual Plan en un éditeur à calques avec outils flottants, redimensionnement de canevas, couleurs, annuler/rétablir, panneau de calques et export PNG/PSD.
- **Contrôles natifs macOS de musique et de la machine** : Ajout de la lecture Spotify et Apple Music via AppleScript, contrôle exact du volume en pourcentage et `machine_control` (luminosité, mode sombre, batterie, Wi-Fi, Bluetooth, contrôle des applications, verrouillage/veille et analyse en lecture seule du disque).
- **Moniteur proactif de valeur et d'hygiène** : Ajout de vérifications en arrière-plan en lecture seule pour les pannes de sites, le nettoyage des anciens Téléchargements (toujours soumis à confirmation) et les automatisations en échec, avec heures calmes et onglet interactif **Développement -> Entrant -> Proactif**.
- **Cadre d'évaluation Battlefield et porte de confiance avant livraison** : Ajout de suites d'évaluation en bac à sable déterministes et avec LLM en direct (`scripts/battlefield_eval.py`) couvrant 134 outils actifs sans aucun schéma obsolète ou vide, plus un collecteur d'échecs récents.
- **Personnalisation du nom du propriétaire et thèmes saisonniers** : Ajout d'un réglage pour personnaliser le nom affiché du propriétaire dans les Paramètres et amélioration des thèmes saisonniers du compositeur.
- **Planification sur fichiers (`<project>/planning/`)** : Ajout du stockage sur disque pour `sitemap.json`, `pages/*.wire` et `tickets/*.md`, avec boutons Récupérer le plan du site, Effacer et Importer des tickets Markdown dédupliqués.
- **Comparaison de plans de site, contrôle de design et chien de garde projet** : Ajout de bordures jaune/vert pour les différences de plan de site, de règles déterministes de conformité design, de construction ciblée par ticket et d'un chien de garde Kanban traitant 3 éléments à la fois (`Backlog -> En cours -> QA`).
- **Kanban « Tout archiver » et améliorations de Rapports** : Ajout d'un bouton Tout archiver aux colonnes Terminé. Mise à niveau de Rapports avec mise en cache SWR, collecteurs de sessions Claude Code et Antigravity, blocs de calendrier déplaçables et redimensionnables par glisser-déposer, commandes de zoom et rapprochement des saisies de temps Tensology.
- **WebRTC Remote et routage de micro virtuel** : Ajustement de la résolution WebRTC par défaut (1920x1200 à 15 FPS) pour réduire la consommation CPU et montante, ajout d'un interrupteur **Activer la diffusion audio** et intégration du basculement automatique du micro virtuel macOS pour l'appuyer-pour-parler à distance.

### Corrections
- **Filtre de silence Whisper et normalisation des tirets** : Filtrage des hallucinations de silence de Whisper (`"Thanks for watching."`, `"Subtitles by..."`) sans supprimer les vraies commandes courtes. Normalisation des tirets cadratins/demi-cadratins Unicode dans les flux en direct, le chat persisté, le TTS et les messages sortants Telegram.
- **Fiabilité des exécutions, récupération anti-blocage et bornage des arguments** : Classement propre des interruptions vocales en `turn_cancelled` au lieu d'exécutions en échec. Réinitialisation des minuteurs d'avancement après les outils longs, bornage des arguments numériques Pydantic hors limites et expiration des baux d'écriture obsolètes de 30 minutes.
- **Suppression de 12 faux blocages d'outils et ajout d'approbations intégrées** : Correction des blocages injustifiés sur les contraintes ciblées, les demandes multi-éléments, les tournures familières avec « no » et les nouveaux brouillons d'e-mails. Ajout de boutons Approuver/Refuser dans Telegram valables 90 s et couverture complète de test en exécution isolée sur les 134 outils.
- **Fin du détournement par la parole réflexive et correction des fils Gmail** : Prévention du déclenchement automatique d'outils sur les réflexions personnelles, hypothèses et négations. Correction du rattachement aux fils lors de la première tentative de `draft_email` et suppression d'un interblocage après redémarrage sur les recherches d'e-mails.
- **Suppression des tours vides silencieux et des hallucinations d'actions** : Ajout de nouvelles tentatives bornées avec repli honnête en cas de réponse LLM vide, ajout d'un garde-fou contre les affirmations d'action sans outil appelé sur tous les fournisseurs et suppression des bannières d'erreurs internes brutes avant l'envoi sur Telegram.
- **Élagage des anciens outils obsolètes et réparation des schémas d'outils** : Suppression de 13 anciens outils de workflow retirés, réparation des 23 outils à paramètres qui émettaient des schémas vides et nettoyage des points de terminaison API `/docs/` vers `/api/agents` et `/api/development`.
- **Finitions Voix, Remote et Rapports** : Consolidation du préchauffage appuyer-pour-parler, extension de la tolérance de pause en mode continu à 1,5 s, filtrage du compartiment Automatisations dans la barre latérale et amélioration des modales de saisie de temps dans Rapports (avec application d'un seuil minimum de 18 minutes par bloc).

## [2.9.7] - 2026-12-03

### Ajouts

- **Visualisations en direct dans le lecteur.** Le visualiseur réagit à l'audio pendant que DecisionsAI parle. Cliquez dessus pour faire défiler les styles. Pour l'activer ou le désactiver pour une apparence, ouvrez-la dans **Préférences → Apparences** et utilisez l'interrupteur **Lecteur vocal**.
- Ajout d'un interrupteur **Annulation d'écho (AEC)** sous **Mode mains libres** dans les menus de l'Oracle et de la barre d'état. Cet interrupteur supplante le mode d'écoute actif.
- **[MailShot](https://github.com/tensology/mailshot)** est une messagerie web de style Gmail que vous pouvez héberger sur votre propre serveur. Elle synchronise les e-mails entrants depuis une boîte IMAP, envoie via SMTP et offre une interface navigateur pour lire, rédiger, rechercher et classer vos e-mails. Avec le connecteur DecisionsAI, vous pouvez rechercher des e-mails, lire des messages ou des fils entiers, télécharger des pièces jointes, créer et lister des brouillons, envoyer avec votre approbation et supprimer des messages.
- Développement peut préparer une nouvelle validation pour un ticket hérité lorsque ses preuves d'origine manquent et orienter les relecteurs vers le fil d'exécution.

### Modifications

- Les nouvelles installations démarrent avec un Oracle de 100 px et une largeur du lecteur vocal fixée à 2,4 fois la taille de l'Oracle. Le ratio est verrouillé par défaut afin que le lecteur s'adapte à l'Oracle.
- Sur macOS, le passage à l'appuyer-pour-parler sélectionne l'audio standard. Le passage en mode continu sélectionne le traitement vocal Apple. La capture micro et la sortie haut-parleur basculent toutes deux en direct, y compris pendant une réponse parlée.
- L'attribution d'un ticket vérifie le backend et le modèle sélectionnés par rapport à la qualification d'exécution enregistrée avant de lancer le travail. La validation et la clôture de workflow conservent les preuves du ticket examiné.

### Corrections

- Le démarrage de la synthèse vocale conserve le chemin audio actuellement sélectionné. L'application de bureau diffuse également les réponses Fish Audio avec une meilleure gestion des phrases.
- Les demandes de suppression d'e-mails utilisent désormais le connecteur mail, et les erreurs MailShot sont affichées à l'utilisateur.
- Les suivis entrants restent rattachés au fil du ticket propriétaire, et les workflows terminés mettent à jour l'historique de leur automatisation associée.
- Les planifications d'automatisations sont plus faciles à modifier sur les écrans étroits.

## [2.9.6] - 2026-11-24

### Nouvelles fonctionnalités

- **Bureau à distance WebRTC.** La vue Ordinateur diffuse par défaut via WebRTC. La mise en page repensée laisse davantage d'espace au flux du bureau, les commandes clavier restant masquées jusqu'au besoin. Les boutons d'écran permettent de passer d'un moniteur à l'autre, et **Tous les écrans** les réunit en un seul bureau.
- **Réponses vocales en streaming dans Remote.** Fish Audio, OpenAI et ElevenLabs diffusent l'audio pendant la synthèse. Kokoro diffuse phrase par phrase. Remote lit le flux PCM dès son arrivée tout en conservant un repli Ogg. ([Modification du streaming audio](https://github.com/tensology/decisionsai/commit/b5493b4c166c84221865b49887da13fda554437e))
- **Concepteur visuel de pages.** Planification peut analyser un projet existant pour en dresser la carte des pages, générer des pochoirs éditables à partir des pages rendues et prévisualiser les changements en formats ordinateur et mobile. Le concepteur inclut annuler, rétablir et suppression de page.
- **Développement piloté par les tickets.** Le travail de code approuvé s'exécute dans le fil lié au ticket. Passer un ticket à **En cours** démarre son chronomètre, et le passer en **QA** le met en pause. Les relecteurs peuvent renvoyer le travail vers **En cours** ou le marquer **Terminé**.

### Ajouts

- Ajout de compétences partagées pour moderniser les interfaces génériques, extraire les jetons de design de sites de référence et tester les parcours rendus avec Playwright CLI. La compétence UI/UX oriente les agents vers le spécialiste adapté à la demande.
- Ajout d'une saisie tactile façon pavé tactile dans la vue Ordinateur de Remote. Un double tapotement effectue un double-clic, un tapotement à deux doigts un clic droit, un glissement à deux doigts fait défiler et le pincement zoome. Maintenez appuyé pour glisser-déposer.
- Ajout d'une bibliothèque Planification pour les widgets, mises en page et modèles réutilisables. Les plans sont enregistrés dans le dossier planning du projet.
- Ajout de rendus d'essai écrits hors du projet et d'aperçus de tickets de construction pour les agents. Les pochoirs préservent les colonnes, espacements, composants hérités et liens entre contrôles et logique applicative.
- Ajout de la création de plusieurs tickets à partir d'une même conversation tout en conservant leurs liens vers le tableau et le fil Développement.
- Ajout de la reprise de workflow dans la revue Développement. L'activité des outils, les fichiers modifiés et les avis restent dans le fil d'origine.
- Ajout d'approbations par ticket pour les modifications de code demandées dans le chat. Les cartes d'approbation sont disponibles sur ordinateur, dans Telegram et dans Remote. Les investigations distinguent les modifications locales de l'accès en lecture seule en production.
- Ajout d'un tri de boîte de réception qui conserve les messages sources et pièces jointes, et prépare un plan de correctif ainsi qu'une réponse pour relecture. Les correctifs pris en charge peuvent être testés sur une copie et vérifiés après approbation. Les brouillons de réponse acceptent des retours écrits ou dictés.
- Ajout de réglages d'agent, de modèle, de voix et d'apparence d'Oracle par conversation, avec sélection d'agent pour les groupes de discussion.
- Ajout de l'annulation d'écho et de l'interruption des réponses parlées pendant les conversations vocales continues sur les configurations compatibles.
- Ajout d'animations Hayley et d'une apparence Llama avec casque audio.
- Concentrateur de mémoire locale partagée : MemPalace épinglé en 3.11.0, avec un seul LaunchAgent `mempalace serve` sur loopback uniquement (port 8766, jeton 0600). L'adaptateur mémoire de Decisions passe désormais par ce concentrateur via MCP/HTTP, avec repli sur journal local, et n'ouvre jamais Chroma tant que le concentrateur est actif.
- `distr.core.mempalace.installer` (installation/désinstallation/statut) et amorçage au premier lancement (`firstrun.maybe_bootstrap`). `installer/install.sh` l'exécute par défaut.
- Raccordement des harnais pour Claude Code, Codex, Cursor, Kilo (relais stdio) et Pi (compétence). Ne s'applique qu'aux harnais installés, sauvegarde les configurations, est idempotent et réversible.
- Capture de frustration (Laya avec repli par expression régulière, masquage activé par défaut) et revue nocturne une nuit sur deux qui soumet des propositions à approuver sans jamais les appliquer automatiquement. Ordre des relecteurs : codex, puis claude, puis LLM Decisions (OpenRouter `minimax/minimax-m3.1-flash`, puis gratuit `thinkingmachines/inkling-small:free`).
- Interrupteurs de désactivation : le paramètre `frustration_capture`, `DECISIONS_FRUSTRATION_CAPTURE`, `DECISIONS_MEMPALACE_HUB` et `DECISIONS_MEMPALACE_HARNESS_WIRING`.
- En mode débogage développeur, une auto-revue quotidienne peut signaler les problèmes récurrents à partir de l'activité récente et suggérer des améliorations à examiner. Elle ne modifie pas les fichiers du projet.
- L'orchestrateur peut surveiller Mailshot pour détecter les problèmes clients (par exemple un tarif de facturation erroné), créer une proposition dans Telegram et Entrant avec un plan de correction et un projet de réponse, et attendre votre approbation avant toute écriture. Il n'envoie pas d'e-mail au client et n'applique pas le tarif de Tensology lorsque ce n'est pas le tarif convenu avec le client.
- Planification peut transformer le plan directeur et les pochoirs de pages d'un projet en tickets de Backlog dans un ordre fixe : d'abord le modèle de base, puis les pages dans l'ordre des dépendances, chacun accompagné du pochoir de page, des critères d'acceptation et des notes de planification.

### Modifications

- Relèvement du plafond de capture WebRTC à 2560 × 1600 et élargissement de la plage de débit binaire pour préserver la netteté sur les écrans haute résolution. ([Modifications WebRTC](https://github.com/tensology/decisionsai/commit/a97503d439ff531c91dfff47a74ef545d2adc90c))
- Extension de l'analyse de Planification pour reconnaître les pages rendues côté serveur et les routes React déclarées dans le code applicatif. L'analyse ignore les bundles générés et réutilise le dernier résultat lorsque les fichiers du projet n'ont pas changé.
- Ajout de vignettes de pages et sauvegarde des positions des nœuds sur la carte de Planification. L'onglet Données réunit désormais les fichiers du projet et le diagramme de base de données.
- Enrichissement de la barre latérale Développement pour afficher projets, tableaux, workflows et tâches actives avec contrôles de lecture. Planification renvoie vers le ticket concerné, et Développement signale les tickets en retard.
- Mise à jour des exécutions de workflows bloquées pour rechercher le contexte manquant, comme le chemin d'un dépôt, et réessayer une fois avant de demander une intervention.
- Regroupement de l'avancement des tâches dans un seul message Telegram mis à jour en continu et ajout d'une ligne d'état dans Remote.
- Alignement de la bande « glisser pour annuler » de Remote avec le bouton vocal maintenu, ajout des compteurs pour Tableaux et Entrant, et association du bouton vocal à l'agent du fil actif.
- Mise à jour du lecteur de lecture à voix haute pour qu'il reste ouvert entre les réponses, gère des phrases plus longues et lise sur demande le contenu du presse-papiers ou le texte sélectionné.
- Mise à jour des requêtes de vision pour utiliser le modèle sélectionné et signaler lorsque l'entrée d'image n'est pas prise en charge. Les résultats de recherche web incluent les titres et les liens sources.
- L'amorçage MemPalace privilégie le paquet installé plutôt que le clone de référence. L'exploration initiale est ignorée tant que le concentrateur gère le palais.
- Planification peut réutiliser une session de test locale enregistrée pour capturer des pages protégées par connexion et associer une page capturée à une route à chemin variable.
- Les tâches lancées depuis Gmail ou une exécution de ticket rendent compte de leurs étapes au fil de l'eau : un message Telegram unique mis à jour, ou une ligne d'état dans l'application Remote lorsqu'une session Remote active est ouverte. Les chronomètres de fil Développement démarrent toujours avec l'exécution et se mettent en pause à la fin.
- La vérification PMC refuse également les outils de dump de base de données (`pg_dump`, `pg_dumpall`, `mysqldump` et `sqlite3`), et non plus seulement les commandes commit, push, deploy et migrate.

### Corrections

- Correction des liens Jira qui affichaient le mauvais projet ou tableau et des actualisations de tableaux qui manquaient les modifications au sein d'une même colonne.
- Correction des conflits de concurrence lors des approbations entre Telegram et Entrant. Les deux canaux mettent à jour la même décision, et une clé de répartition partagée empêche le ticket de démarrer deux fois. Les suggestions d'Initiative refusées ou résolues restent écartées.
- Correction de la vérification d'expiration sur ordinateur qui empêchait de lancer ou de combiner les propositions Entrant habituelles. Les actions Initiative expirées nécessitent une nouvelle approbation.
- Correction de la perte de messages Telegram et d'appuis sur boutons lors de brèves déconnexions du bureau. Le relais les met en file jusqu'à 15 minutes et les rejoue à la reconnexion. Les identifiants de rappel sont conservés entre les redémarrages pour éviter toute exécution en double.
- Correction de la disparition des commandes clavier et d'affichage de Remote lors de la reconnexion du flux WebRTC.
- Correction des réponses Remote perdues lors des reconnexions du relais. Les nouvelles tentatives de livraison conservent la demande d'origine afin qu'un suivi vocal reprenne la même exécution.
- Correction de l'audio en double lorsque plusieurs pages Remote étaient ouvertes. Seule la page à l'origine de la demande lit la réponse.
- Correction du chat paraissant figé pendant que `message_agent` attendait la réponse d'un autre agent. Le chat indique quel agent répond et efface le statut à la fin de l'appel. ([Correction progression agent](https://github.com/tensology/decisionsai/commit/7ec850a849c19b4a8feaf6dbd6fe60a0845cb59b))
- Correction des exécutions de workflows marquées en échec alors que le modèle de secours configuré travaillait encore.
- Correction de réponses remplacées qui étaient rejouées dans le lecteur à voix haute.
- Correction des animations Hayley qui ne se lisaient pas dans Safari en les encodant en VP9 profil 0. ([Correction animation Safari](https://github.com/tensology/decisionsai/commit/8867ffcdb946066a18c4c46b80cee0196bb783d1))
- Correction des appels LiteLLM en arrière-plan qui ignoraient la clé fournisseur enregistrée dans les Paramètres. Le contrôle au démarrage invite à configurer un fournisseur lorsqu'aucun fournisseur utilisable n'est défini.

### Sécurité

- Interdiction pour les outils projet de lire les fichiers d'identifiants et masquage des valeurs d'identifiants reconnues dans les sorties d'outils et de chat.
- Remplacement du jeton d'URL de mises à jour en direct par un ticket de flux à usage unique.
- Restriction des captures d'aperçu de Planification aux requêtes `GET` afin que le rendu d'une page ne puisse pas soumettre un formulaire.

## [2.9.5] - 2026-11-07

### Ajouts

- Empaquetage de l'application portable Apple Silicon au format DMG.
- Ajout du choix du moteur vocal local et de la voix pendant la configuration initiale, aux côtés de la configuration des fournisseurs cloud.
- Ajout de la recherche et de l'installation des mises à jour depuis les Paramètres pour les installations Git.
- Ajout d'un accès autonome à Pi CLI dans Développement et facilitation du repli de la barre latérale.
- Le DMG Apple Silicon embarque Python et les dépendances natives, permettant à l'application de fonctionner sans installation Python séparée. Les paramètres et téléchargements sont stockés dans Application Support sur macOS.
- Ajout des téléchargements optionnels pour la reconnaissance vocale Vosk et Whisper ainsi que d'un pack média d'avatars séparé. Les téléchargements de modèles affichent leur progression et sont vérifiés avant activation.
- Ajout d'une vérification des mises à jour en arrière-plan dans l'application macOS empaquetée. Lorsqu'une nouvelle version stable est disponible, l'application propose un lien vers la page de téléchargement pour une installation manuelle.
- Ajout d'un sélecteur de son de notification et de fils de workflow partagés.
- Ajout d'une vue de proposition Entrant avec onglets distincts Détails, Tâches, Fichiers et Source.
- Ajout de la fusion par glisser-déposer pour les propositions Entrant appartenant au même projet.
- Ajout de plages horaires cron, de règles de notification et de l'exécution en lecture seule pour les Automatisations planifiées.
- Ajout de la réponse rapide par e-mail dans Entrant et de la recherche Gmail en lecture seule pour les workflows planifiés.
- Ajout de la publication planifiée d'un élément média unique sur le statut WhatsApp et d'un compte rendu distinct pour les simulations à blanc.
- Ajout de classes de workflows gérées et d'un routeur de tickets qui consigne pourquoi il a choisi un workflow.

### Modifications

- Fiabilisation des interruptions en appuyer-pour-parler et limitation de l'accumulation de parole en attente derrière des tâches plus récentes.
- Mise à jour des rapports de workflows pour distinguer les exécutions terminées des exécutions arrêtées et afficher le décompte de jetons rapporté par l'outil de code.
- Mise en cache locale pendant 24 heures des photos de profil des conversations WhatsApp associées.
- Mise en cache de la liste des propositions Entrant afin que les actualisations puissent la mettre à jour sans vider la vue affichée.
- Ajustement des mises en page Actions, Extraits et Paramètres pour les petits écrans.
- Actualisation sur place des contrats de workflows gérés au démarrage afin que les workflows existants récupèrent les changements de phases.

### Corrections

- Correction de la recherche de personnalité vocale personnalisée et conservation de la voix configurée à l'ouverture des paramètres du chat.
- Correction des nouvelles exécutions de workflows utilisant d'anciens liens et marquant des étapes comme terminées lorsque le résultat n'était pas concluant.
- Correction des plantages de la barre d'état macOS déclenchés par le démarrage ou l'arrêt de l'appuyer-pour-parler et de la dictée. Les mises à jour de la barre d'état s'exécutent désormais au tour suivant de la boucle d'événements.
- Correction de la boucle de plantage au démarrage de Whisper causée par un chemin de bibliothèque native incorrect dans `pywhispercpp`.
- Correction de la perte des premiers jetons dans le chat en direct, y compris pour les réponses dictées. Le premier jeton peut créer la bulle de réponse, et les événements utilisent l'identifiant de conversation auquel le navigateur est abonné.
- Correction de l'arrêt des mises à jour du chat en direct après une reconnexion WebSocket. Le navigateur se réabonne sans rafraîchissement de page.
- Correction des jetons de chat n'apparaissant qu'une fois l'onglet du navigateur redevenu actif. Les jetons entrants ne dépendent plus d'une frame d'animation pour s'afficher.
- Correction des réponses Fish Audio lues trop rapidement lorsque la synthèse et la lecture appliquaient toutes deux la vitesse sélectionnée.
- Correction de la lecture à voix haute perdant des phrases ou mettant en file plusieurs lectures de la page À propos. L'arrêt fonctionne aussi sans conversation active.
- Correction des conversations WhatsApp figées après un redémarrage. La reconnexion récupère les messages manqués, et Entrant associe plus fiablement les identifiants de conversations WhatsApp liées.
- Correction de la détection lente des périphériques qui bloquait l'agent vocal. Les sondes mettent désormais leurs résultats en cache, espacent les tentatives après échec et actualisent le périphérique par défaut lorsqu'il change.
- Correction des réponses par e-mail utilisant un identifiant de fil comme adresse de destinataire.
- Correction des schémas d'outils imbriqués rejetés par les fournisseurs stricts tels que Gemini.
- Limitation du délai de recherche mémoire afin qu'un service mémoire local lent ne puisse plus bloquer chaque tour de chat.
- Correction d'Initiative proposant à répétition des tâches qui ne pouvaient pas progresser.
- Conservation du workflow routé lorsque la mise à jour de son fil Développement échouait.

-- Struktur der Nexus-Datenbank (nur Tabellen, keine Daten). Stand: Export der Produktion vom 2026-11-06.
-- Bei jeder Migration mit anpassen — die Tests (tests/) legen ihre Datenbank daraus an.
-- Reihenfolge egal: Fremdschlüssel werden beim Anlegen nicht geprüft.

SET FOREIGN_KEY_CHECKS = 0;

CREATE TABLE `auto_roles` (
  `guild_id` bigint(20) NOT NULL,
  `target` enum('members','bots') NOT NULL,
  `role_id` bigint(20) NOT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`guild_id`,`target`,`role_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `automod_escalation` (
  `guild_id` bigint(20) NOT NULL,
  `enabled` tinyint(1) NOT NULL DEFAULT 0,
  `steps` longtext CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL DEFAULT '[]' CHECK (json_valid(`steps`)),
  PRIMARY KEY (`guild_id`),
  CONSTRAINT `fk_automod_escalation_guild` FOREIGN KEY (`guild_id`) REFERENCES `guild_settings` (`guild_id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `automod_link_settings` (
  `guild_id` bigint(20) NOT NULL,
  `block_invites` tinyint(1) NOT NULL DEFAULT 1,
  `allow_support` tinyint(1) NOT NULL DEFAULT 1,
  `blocked_domains` longtext CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL DEFAULT '[]' CHECK (json_valid(`blocked_domains`)),
  `partner_codes` longtext CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL DEFAULT '[]' CHECK (json_valid(`partner_codes`)),
  PRIMARY KEY (`guild_id`),
  CONSTRAINT `fk_automod_link_settings_guild` FOREIGN KEY (`guild_id`) REFERENCES `guild_settings` (`guild_id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `automod_paused_rules` (
  `guild_id` bigint(20) NOT NULL,
  `rule_id` bigint(20) NOT NULL,
  PRIMARY KEY (`guild_id`,`rule_id`),
  CONSTRAINT `fk_automod_paused_rules_guild` FOREIGN KEY (`guild_id`) REFERENCES `guild_settings` (`guild_id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `automod_rules` (
  `guild_id` bigint(20) NOT NULL,
  `rule_id` bigint(20) NOT NULL,
  `kind` varchar(16) NOT NULL,
  PRIMARY KEY (`guild_id`,`rule_id`),
  CONSTRAINT `fk_automod_rules_guild` FOREIGN KEY (`guild_id`) REFERENCES `guild_settings` (`guild_id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `automod_strikes` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `guild_id` bigint(20) NOT NULL,
  `user_id` bigint(20) NOT NULL,
  `rule_kind` varchar(16) NOT NULL,
  `created_at` datetime NOT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_automod_strikes_user` (`guild_id`,`user_id`,`created_at`),
  KEY `idx_automod_strikes_created` (`created_at`),
  CONSTRAINT `fk_automod_strikes_guild` FOREIGN KEY (`guild_id`) REFERENCES `guild_settings` (`guild_id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `content_blocks` (
  `guild_id` bigint(20) NOT NULL,
  `reason` varchar(500) DEFAULT NULL,
  `blocked_at` datetime NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`guild_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `dashboard_sessions` (
  `id` varchar(64) NOT NULL,
  `discord_user_id` varchar(32) NOT NULL,
  `username` varchar(64) NOT NULL,
  `global_name` varchar(64) DEFAULT NULL,
  `avatar_url` varchar(255) DEFAULT NULL,
  `access_token` varchar(255) NOT NULL,
  `refresh_token` varchar(255) NOT NULL,
  `expires_at` datetime NOT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  KEY `idx_discord_user` (`discord_user_id`),
  KEY `idx_expires_at` (`expires_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `dashboard_dismissed_issues` (
  `guild_id` bigint(20) NOT NULL,
  `issue_key` char(32) NOT NULL,
  `dismissed_at` timestamp NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`guild_id`,`issue_key`),
  CONSTRAINT `fk_dashboard_dismissed_issues_guild` FOREIGN KEY (`guild_id`) REFERENCES `guild_settings` (`guild_id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `embed_posts` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `embed_id` int(11) NOT NULL,
  `guild_id` bigint(20) NOT NULL,
  `channel_id` bigint(20) NOT NULL,
  `message_id` bigint(20) NOT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  KEY `idx_embed` (`embed_id`),
  KEY `idx_guild` (`guild_id`),
  CONSTRAINT `embed_posts_ibfk_1` FOREIGN KEY (`embed_id`) REFERENCES `saved_embeds` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `feature_limits` (
  `feature_key` varchar(50) NOT NULL,
  `free_limit` int(11) NOT NULL,
  `premium_limit` int(11) NOT NULL,
  PRIMARY KEY (`feature_key`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `giveaway_entries` (
  `giveaway_id` int(11) NOT NULL,
  `user_id` bigint(20) NOT NULL,
  `entered_at` datetime NOT NULL DEFAULT current_timestamp(),
  `won` tinyint(1) NOT NULL DEFAULT 0,
  PRIMARY KEY (`giveaway_id`,`user_id`),
  CONSTRAINT `giveaway_entries_ibfk_1` FOREIGN KEY (`giveaway_id`) REFERENCES `giveaways` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `giveaways` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `guild_id` bigint(20) NOT NULL,
  `channel_id` bigint(20) NOT NULL,
  `message_id` bigint(20) NOT NULL,
  `host_id` bigint(20) NOT NULL,
  `prize` text NOT NULL,
  `winners_count` int(11) NOT NULL DEFAULT 1,
  `status` enum('running','ended','cancelled') NOT NULL DEFAULT 'running',
  `end_time` datetime NOT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_message` (`message_id`),
  KEY `idx_guild` (`guild_id`),
  KEY `idx_status_end` (`status`,`end_time`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `greeting_messages` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `guild_id` bigint(20) NOT NULL,
  `kind` enum('welcome','boost','goodbye') NOT NULL,
  `message` text NOT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  KEY `idx_guild_kind` (`guild_id`,`kind`),
  CONSTRAINT `fk_greeting_messages_guild` FOREIGN KEY (`guild_id`) REFERENCES `guild_settings` (`guild_id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `greeting_settings` (
  `guild_id` bigint(20) NOT NULL,
  `kind` enum('welcome','boost','goodbye') NOT NULL,
  `style` enum('embed','text') NOT NULL DEFAULT 'embed',
  `title` varchar(256) DEFAULT NULL,
  `image_url` varchar(500) DEFAULT NULL,
  `color` int(10) unsigned DEFAULT NULL,
  `mention_user` tinyint(1) NOT NULL DEFAULT 0,
  `wait_for_rules` tinyint(1) NOT NULL DEFAULT 0,
  `tier_message` tinyint(1) NOT NULL DEFAULT 0,
  PRIMARY KEY (`guild_id`,`kind`),
  CONSTRAINT `fk_greeting_settings_guild` FOREIGN KEY (`guild_id`) REFERENCES `guild_settings` (`guild_id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- Sprache der Discord-App bei Interaktionen, je Server: nur Zahlen, keine Nutzer (cogs/client_locales.py)
CREATE TABLE `guild_client_locales` (
  `guild_id` bigint(20) NOT NULL,
  `locale` varchar(10) NOT NULL,
  `users` int(10) unsigned NOT NULL DEFAULT 0,
  PRIMARY KEY (`guild_id`,`locale`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `guild_limit_overrides` (
  `guild_id` bigint(20) NOT NULL,
  `feature_key` varchar(50) NOT NULL,
  `limit_value` int(11) NOT NULL,
  PRIMARY KEY (`guild_id`,`feature_key`),
  KEY `guild_limit_overrides_ibfk_1` (`feature_key`),
  CONSTRAINT `guild_limit_overrides_ibfk_1` FOREIGN KEY (`feature_key`) REFERENCES `feature_limits` (`feature_key`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `guild_ping_roles` (
  `guild_id` bigint(20) NOT NULL,
  `platform` enum('all','twitch','youtube','kick') NOT NULL,
  `role_id` bigint(20) NOT NULL,
  PRIMARY KEY (`guild_id`,`platform`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `guild_settings` (
  `guild_id` bigint(20) NOT NULL,
  `log_channel_id` bigint(20) DEFAULT NULL,
  `rules_channel_id` bigint(20) DEFAULT NULL,
  `welcome_channel_id` bigint(20) DEFAULT NULL,
  `goodbye_enabled` tinyint(1) NOT NULL DEFAULT 0,
  `goodbye_channel_id` bigint(20) DEFAULT NULL,
  `modules` longtext CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL DEFAULT '{"moderation": true, "levels": false, "welcome": false, "reaction_roles": false, "boosts": false, "embeds": false, "automod": false, "stream_alerts": true, "tickets": true}' CHECK (json_valid(`modules`)),
  `setup_complete` tinyint(1) NOT NULL DEFAULT 0,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  `color` int(11) DEFAULT 62932,
  `locale` varchar(5) NOT NULL DEFAULT 'en',
  `boost_channel_id` bigint(20) DEFAULT NULL,
  `left_at` datetime DEFAULT NULL,
  `timezone` varchar(50) NOT NULL DEFAULT 'UTC',
  `announcements_enabled` tinyint(1) NOT NULL DEFAULT 0,
  `announcement_channel_id` bigint(20) DEFAULT NULL,
  `antinuke` tinyint(1) NOT NULL DEFAULT 0,
  `honeypot_channel_id` bigint(20) DEFAULT NULL,
  `ticket_log_channel_id` bigint(20) DEFAULT NULL,
  `brand_role_id` bigint(20) DEFAULT NULL,
  PRIMARY KEY (`guild_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `guild_subscriptions` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `guild_id` bigint(20) NOT NULL,
  `channel_id` bigint(20) NOT NULL,
  `monitored_channel_id` int(11) NOT NULL,
  `message` text DEFAULT NULL,
  `created_at` datetime DEFAULT current_timestamp(),
  `last_live_alert_at` datetime DEFAULT NULL,
  `live_message_id` bigint(20) unsigned DEFAULT NULL,
  `live_message_channel_id` bigint(20) unsigned DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_guild_channel` (`guild_id`,`monitored_channel_id`),
  KEY `monitored_channel_id` (`monitored_channel_id`),
  CONSTRAINT `guild_subscriptions_ibfk_1` FOREIGN KEY (`monitored_channel_id`) REFERENCES `monitored_channels` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `honeypot_settings` (
  `guild_id` bigint(20) NOT NULL,
  `message_id` bigint(20) DEFAULT NULL,
  `warn_title` varchar(256) DEFAULT NULL,
  `warn_text` text DEFAULT NULL,
  `catches` int(10) unsigned NOT NULL DEFAULT 0,
  `timeout_days` tinyint(3) unsigned NOT NULL DEFAULT 7,
  `punish_members` enum('timeout','kick','ban') NOT NULL DEFAULT 'timeout',
  `punish_bots` enum('timeout','kick','ban') NOT NULL DEFAULT 'kick',
  PRIMARY KEY (`guild_id`),
  CONSTRAINT `fk_honeypot_settings_guild` FOREIGN KEY (`guild_id`) REFERENCES `guild_settings` (`guild_id`) ON DELETE CASCADE,
  CONSTRAINT `chk_honeypot_days` CHECK (`timeout_days` between 1 and 28)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `level_roles` (
  `guild_id` bigint(20) NOT NULL,
  `level` smallint(6) NOT NULL,
  `role_id` bigint(20) NOT NULL,
  PRIMARY KEY (`guild_id`,`level`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `levels` (
  `guild_id` bigint(20) NOT NULL,
  `user_id` bigint(20) NOT NULL,
  `xp` int(11) NOT NULL DEFAULT 0,
  `level` int(11) NOT NULL DEFAULT 1,
  `last_xp` datetime DEFAULT NULL,
  PRIMARY KEY (`guild_id`,`user_id`),
  KEY `idx_guild_xp` (`guild_id`,`xp`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `levels_excluded_channels` (
  `guild_id` bigint(20) NOT NULL,
  `channel_id` bigint(20) NOT NULL,
  PRIMARY KEY (`guild_id`,`channel_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `levels_excluded_roles` (
  `guild_id` bigint(20) NOT NULL,
  `role_id` bigint(20) NOT NULL,
  PRIMARY KEY (`guild_id`,`role_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `levels_settings` (
  `guild_id` bigint(20) NOT NULL,
  `xp_min` int(11) NOT NULL DEFAULT 15,
  `xp_max` int(11) NOT NULL DEFAULT 25,
  `cooldown` smallint(5) unsigned NOT NULL DEFAULT 60,
  `levelup_channel_id` bigint(20) DEFAULT NULL,
  `mee6_imported_at` datetime DEFAULT NULL,
  `voice_xp_enabled` tinyint(1) NOT NULL DEFAULT 0,
  `voice_xp_min` int(11) NOT NULL DEFAULT 5,
  `voice_xp_max` int(11) NOT NULL DEFAULT 8,
  PRIMARY KEY (`guild_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `live_streams` (
  `monitored_channel_id` int(11) NOT NULL,
  `url` varchar(255) NOT NULL,
  `title` varchar(255) DEFAULT NULL,
  `category_id` varchar(32) DEFAULT NULL,
  `category_name` varchar(255) DEFAULT NULL,
  `mature` tinyint(1) NOT NULL DEFAULT 0,
  `avatar_url` varchar(500) DEFAULT NULL,
  `image_url` varchar(500) DEFAULT NULL,
  `image_attached` tinyint(1) NOT NULL DEFAULT 0,
  `started_at` datetime NOT NULL DEFAULT current_timestamp(),
  `updated_at` datetime NOT NULL DEFAULT current_timestamp() ON UPDATE current_timestamp(),
  PRIMARY KEY (`monitored_channel_id`),
  CONSTRAINT `live_streams_ibfk_1` FOREIGN KEY (`monitored_channel_id`) REFERENCES `monitored_channels` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `monitored_channels` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `platform` enum('twitch','youtube','kick') NOT NULL,
  `platform_channel_id` varchar(100) NOT NULL,
  `streamer_name` varchar(100) NOT NULL,
  `live` tinyint(1) NOT NULL DEFAULT 0,
  `last_checked` datetime DEFAULT NULL,
  `eventsub_online_id` varchar(64) DEFAULT NULL,
  `eventsub_offline_id` varchar(64) DEFAULT NULL,
  `eventsub_update_id` varchar(64) DEFAULT NULL,
  `youtube_uploads_playlist_id` varchar(64) DEFAULT NULL,
  `youtube_last_video_id` varchar(32) DEFAULT NULL,
  `youtube_websub_expires_at` datetime DEFAULT NULL,
  `offline_since` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_platform_channel` (`platform`,`platform_channel_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `premium` (
  `guild_id` bigint(20) NOT NULL,
  `expires_at` datetime DEFAULT NULL,
  `source` enum('discord','gift','manual') NOT NULL DEFAULT 'gift',
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  `updated_at` datetime DEFAULT NULL ON UPDATE current_timestamp(),
  PRIMARY KEY (`guild_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `reaction_role_groups` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `guild_id` bigint(20) NOT NULL,
  `name` varchar(100) NOT NULL,
  `mode` enum('toggle','unique') NOT NULL DEFAULT 'toggle',
  PRIMARY KEY (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `reaction_role_messages` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `guild_id` bigint(20) NOT NULL,
  `channel_id` bigint(20) NOT NULL,
  `message_id` bigint(20) NOT NULL,
  `title` varchar(256) NOT NULL,
  `description` text NOT NULL,
  `display_mode` enum('reaction','dropdown') NOT NULL DEFAULT 'reaction',
  PRIMARY KEY (`id`),
  UNIQUE KEY `idx_guild_message` (`guild_id`,`message_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `reaction_roles` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `guild_id` bigint(20) NOT NULL,
  `channel_id` bigint(20) NOT NULL,
  `message_id` bigint(20) NOT NULL,
  `role_id` bigint(20) NOT NULL,
  `emoji` varchar(100) NOT NULL,
  `mode` enum('toggle','unique') NOT NULL DEFAULT 'toggle',
  `group_id` int(11) DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_message` (`guild_id`,`message_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `saved_embeds` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `guild_id` bigint(20) NOT NULL,
  `name` varchar(100) NOT NULL,
  `title` varchar(256) NOT NULL,
  `description` text NOT NULL,
  `color` int(11) DEFAULT NULL,
  `scheduled_at` datetime DEFAULT NULL,
  `channel_id` bigint(20) DEFAULT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  KEY `idx_guild` (`guild_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `stream_schedule_custom` (
  `guild_id` bigint(20) NOT NULL,
  `monitored_channel_id` int(11) NOT NULL,
  `description` text DEFAULT NULL,
  `image` mediumblob DEFAULT NULL,
  `image_hash` char(64) DEFAULT NULL,
  `updated_at` datetime NOT NULL DEFAULT current_timestamp() ON UPDATE current_timestamp(),
  PRIMARY KEY (`guild_id`,`monitored_channel_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `stream_schedule_events` (
  `guild_id` bigint(20) NOT NULL,
  `monitored_channel_id` int(11) NOT NULL,
  `segment_id` varchar(255) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  `event_id` bigint(20) DEFAULT NULL,
  `start_time` datetime NOT NULL,
  `fingerprint` char(64) NOT NULL,
  PRIMARY KEY (`guild_id`,`monitored_channel_id`,`segment_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `stream_schedule_sync` (
  `guild_id` bigint(20) NOT NULL,
  `monitored_channel_id` int(11) NOT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  `last_synced_at` datetime DEFAULT NULL,
  `last_error` varchar(32) DEFAULT NULL,
  `image_source` enum('banner','offline','none','custom') NOT NULL DEFAULT 'banner',
  PRIMARY KEY (`guild_id`,`monitored_channel_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `streamer_links` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `guild_id` bigint(20) NOT NULL,
  `subscription_a_id` int(11) NOT NULL,
  `subscription_b_id` int(11) NOT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_link` (`guild_id`,`subscription_a_id`,`subscription_b_id`),
  KEY `idx_sub_a` (`subscription_a_id`),
  KEY `idx_sub_b` (`subscription_b_id`),
  CONSTRAINT `streamer_links_ibfk_1` FOREIGN KEY (`subscription_a_id`) REFERENCES `guild_subscriptions` (`id`) ON DELETE CASCADE,
  CONSTRAINT `streamer_links_ibfk_2` FOREIGN KEY (`subscription_b_id`) REFERENCES `guild_subscriptions` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `shield_whitelist` (
  `guild_id` bigint(20) NOT NULL,
  `target_id` bigint(20) NOT NULL,
  `kind` enum('bot','role') NOT NULL,
  `added_by` bigint(20) NOT NULL,
  `added_at` timestamp NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`guild_id`,`target_id`),
  CONSTRAINT `fk_shield_whitelist_guild` FOREIGN KEY (`guild_id`) REFERENCES `guild_settings` (`guild_id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `shield_guild_assets` (
  `guild_id` bigint(20) NOT NULL,
  `kind` enum('icon','banner') NOT NULL,
  `asset_key` varchar(64) NOT NULL,
  `image` mediumblob NOT NULL,
  `updated_at` timestamp NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`guild_id`,`kind`),
  CONSTRAINT `fk_shield_guild_assets_guild` FOREIGN KEY (`guild_id`) REFERENCES `guild_settings` (`guild_id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `support_access` (
  `guild_id` bigint(20) NOT NULL,
  `channel_id` bigint(20) NOT NULL,
  `verified_by` bigint(20) NOT NULL,
  `verified_at` datetime NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`channel_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `support_pins` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `guild_id` bigint(20) NOT NULL,
  `pin` char(8) NOT NULL,
  `expires_at` datetime NOT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_pin` (`pin`),
  KEY `idx_expires` (`expires_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `ticket_categories` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `guild_id` bigint(20) NOT NULL,
  `name` varchar(100) NOT NULL,
  `category_channel_id` bigint(20) NOT NULL,
  `position` int(11) NOT NULL DEFAULT 0,
  `ticket_counter` int(11) NOT NULL DEFAULT 0,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  `form_id` int(11) DEFAULT NULL,
  `panel_id` int(11) DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_guild` (`guild_id`),
  KEY `idx_form` (`form_id`),
  KEY `idx_panel` (`panel_id`),
  CONSTRAINT `fk_ticket_categories_form` FOREIGN KEY (`form_id`) REFERENCES `ticket_forms` (`id`) ON DELETE SET NULL,
  CONSTRAINT `fk_ticket_categories_panel` FOREIGN KEY (`panel_id`) REFERENCES `ticket_panels` (`id`) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `ticket_category_roles` (
  `category_id` int(11) NOT NULL,
  `role_id` bigint(20) NOT NULL,
  PRIMARY KEY (`category_id`,`role_id`),
  CONSTRAINT `ticket_category_roles_ibfk_1` FOREIGN KEY (`category_id`) REFERENCES `ticket_categories` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `ticket_form_fields` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `form_id` int(11) NOT NULL,
  `position` tinyint(3) unsigned NOT NULL,
  `type` enum('short','paragraph','select','radio','checkboxes','checkbox','user','role','channel','file','text') NOT NULL,
  `label` varchar(45) NOT NULL DEFAULT '',
  `description` varchar(1000) DEFAULT NULL,
  `placeholder` varchar(100) DEFAULT NULL,
  `required` tinyint(1) NOT NULL DEFAULT 1,
  `min_length` smallint(5) unsigned DEFAULT NULL,
  `max_length` smallint(5) unsigned DEFAULT NULL,
  `max_values` tinyint(3) unsigned DEFAULT NULL,
  `options` longtext CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL CHECK (json_valid(`options`)),
  `file_types` longtext CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL CHECK (json_valid(`file_types`)),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_form_position` (`form_id`,`position`),
  CONSTRAINT `ticket_form_fields_ibfk_1` FOREIGN KEY (`form_id`) REFERENCES `ticket_forms` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `ticket_forms` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `guild_id` bigint(20) NOT NULL,
  `name` varchar(100) NOT NULL,
  `title` varchar(45) NOT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  KEY `idx_guild` (`guild_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `ticket_panels` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `guild_id` bigint(20) NOT NULL,
  `name` varchar(100) NOT NULL,
  `channel_id` bigint(20) DEFAULT NULL,
  `message_id` bigint(20) DEFAULT NULL,
  `title` varchar(256) NOT NULL,
  `description` varchar(1000) NOT NULL DEFAULT '',
  `mode` enum('buttons','dropdown') NOT NULL DEFAULT 'buttons',
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  KEY `idx_guild` (`guild_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `ticket_settings` (
  `guild_id` bigint(20) NOT NULL,
  `panel_channel_id` bigint(20) DEFAULT NULL,
  `panel_message_id` bigint(20) DEFAULT NULL,
  `panel_title` varchar(256) DEFAULT NULL,
  `panel_description` varchar(1000) DEFAULT NULL,
  `panel_mode` enum('buttons','dropdown') NOT NULL DEFAULT 'buttons',
  `closure_timeout_hours` smallint(5) unsigned NOT NULL DEFAULT 72,
  `deletion_delay_hours` smallint(5) unsigned NOT NULL DEFAULT 24,
  PRIMARY KEY (`guild_id`),
  CONSTRAINT `fk_ticket_settings_guild` FOREIGN KEY (`guild_id`) REFERENCES `guild_settings` (`guild_id`) ON DELETE CASCADE,
  CONSTRAINT `chk_ticket_closure` CHECK (`closure_timeout_hours` between 1 and 168),
  CONSTRAINT `chk_ticket_deletion` CHECK (`deletion_delay_hours` between 1 and 168)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `tickets` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `guild_id` bigint(20) NOT NULL,
  `channel_id` bigint(20) NOT NULL,
  `user_id` bigint(20) NOT NULL,
  `category_id` int(11) DEFAULT NULL,
  `status` enum('open','pending_closure','closed') NOT NULL DEFAULT 'open',
  `ticket_number` int(11) NOT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  `closure_requested_at` datetime DEFAULT NULL,
  `closed_at` datetime DEFAULT NULL,
  `closed_by_type` enum('user_confirmed','auto_timeout','support_forced') DEFAULT NULL,
  `closed_by_user_id` bigint(20) DEFAULT NULL,
  `close_reason` text DEFAULT NULL,
  `scheduled_deletion_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_channel` (`channel_id`),
  KEY `idx_guild_user` (`guild_id`,`user_id`),
  KEY `idx_category` (`category_id`),
  KEY `idx_status` (`status`),
  KEY `idx_scheduled_deletion` (`scheduled_deletion_at`),
  CONSTRAINT `tickets_ibfk_1` FOREIGN KEY (`category_id`) REFERENCES `ticket_categories` (`id`) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `topgg_votes` (
  `user_id` bigint(20) NOT NULL,
  `expires_at` datetime NOT NULL,
  PRIMARY KEY (`user_id`),
  KEY `idx_topgg_votes_expires` (`expires_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `warnings` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `guild_id` bigint(20) NOT NULL,
  `user_id` bigint(20) NOT NULL,
  `moderator_id` bigint(20) NOT NULL,
  `reason` text NOT NULL,
  `created_at` datetime NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`id`),
  KEY `idx_guild_user` (`guild_id`,`user_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `youtube_upload_settings` (
  `subscription_id` int(11) NOT NULL,
  `videos` tinyint(1) NOT NULL DEFAULT 0,
  `shorts` tinyint(1) NOT NULL DEFAULT 0,
  `ping` tinyint(1) NOT NULL DEFAULT 0,
  `channel_id` bigint(20) DEFAULT NULL,
  `message` text DEFAULT NULL,
  PRIMARY KEY (`subscription_id`),
  CONSTRAINT `youtube_upload_settings_ibfk_1` FOREIGN KEY (`subscription_id`) REFERENCES `guild_subscriptions` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE `youtube_videos_seen` (
  `monitored_channel_id` int(11) NOT NULL,
  `video_id` varchar(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  `kind` enum('video','short','live') NOT NULL,
  `seen_at` datetime NOT NULL DEFAULT current_timestamp(),
  PRIMARY KEY (`monitored_channel_id`,`video_id`),
  KEY `idx_seen_at` (`seen_at`),
  CONSTRAINT `youtube_videos_seen_ibfk_1` FOREIGN KEY (`monitored_channel_id`) REFERENCES `monitored_channels` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

SET FOREIGN_KEY_CHECKS = 1;

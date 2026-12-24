package com.japysoft.japyscope.data.api

import org.json.JSONObject

data class CatalogItem(
    val id: Int,
    val name: String,
    val ra: String,
    val dec: String,
    val type: String,
    val note: String,
) {
    companion object {
        fun fromJson(json: JSONObject) = CatalogItem(
            id = json.getInt("id"),
            name = json.getString("name"),
            ra = json.optString("ra", ""),
            dec = json.optString("dec", ""),
            type = json.optString("type", ""),
            note = json.optString("note", ""),
        )
    }
}

data class LookupResult(
    val name: String,
    val ra: String,
    val dec: String,
    val type: String,
) {
    companion object {
        fun fromJson(json: JSONObject) = LookupResult(
            name = json.getString("name"),
            ra = json.getString("ra"),
            dec = json.getString("dec"),
            type = json.optString("type", ""),
        )
    }
}

data class Catalog(
    val id: Int,
    val name: String,
    val items: List<CatalogItem>,
) {
    companion object {
        fun fromJson(json: JSONObject): Catalog {
            val itemsJson = json.optJSONArray("items")
            val items = buildList {
                for (i in 0 until (itemsJson?.length() ?: 0)) add(CatalogItem.fromJson(itemsJson!!.getJSONObject(i)))
            }
            return Catalog(id = json.getInt("id"), name = json.getString("name"), items = items)
        }
    }
}

data class MountStatus(
    val state: Map<String, String>,
    val indiserverRunning: Boolean,
    val driverRunning: Boolean,
    val live: Boolean,
    val telemetry: Map<String, String>,
) {
    val indiConnected: String? get() = state["indi_connected"]

    companion object {
        fun fromJson(json: JSONObject): MountStatus {
            val stateJson = json.optJSONObject("state") ?: JSONObject()
            val state = stateJson.keys().asSequence().associateWith { stateJson.getString(it) }
            val indi = json.optJSONObject("indi") ?: JSONObject()
            val telemetryJson = json.optJSONObject("telemetry") ?: JSONObject()
            val telemetry = telemetryJson.keys().asSequence().associateWith { telemetryJson.getString(it) }
            return MountStatus(
                state = state,
                indiserverRunning = indi.optBoolean("indiserver", false),
                driverRunning = indi.optBoolean("driver", false),
                live = json.optBoolean("live", false),
                telemetry = telemetry,
            )
        }
    }
}

data class QueuedEvent(val objectName: String, val endedAt: Double)

const val DEFAULT_VISUAL_ASTRO_WEB_URL = "https://visastro-dev.bombol.space"

data class VisualAstroState(
    val linked: Boolean,
    val authFailed: Boolean,
    val queued: Int,
    val queuedEvents: List<QueuedEvent>,
    val code: String?,
    val remainingSeconds: Int,
    val deviceIp: String,
    /** Visual Astro's web app for this device's backend; [DEFAULT_VISUAL_ASTRO_WEB_URL] when the
     * device (an older firmware, say) does not say. */
    val webUrl: String = DEFAULT_VISUAL_ASTRO_WEB_URL,
) {
    companion object {
        fun fromJson(json: JSONObject): VisualAstroState {
            val va = json.optJSONObject("visual_astro") ?: JSONObject()
            return VisualAstroState(
                linked = va.optBoolean("linked", false),
                authFailed = va.optBoolean("auth_failed", false),
                queued = va.optInt("queued", 0),
                queuedEvents = buildList {
                    val array = va.optJSONArrayOrEmpty("queued_events")
                    for (i in 0 until array.length()) {
                        val item = array.getJSONObject(i)
                        add(QueuedEvent(item.optString("object", ""), item.optDouble("ended_at", 0.0)))
                    }
                },
                // org.json's optString() renders a JSON null value as the literal string "null".
                code = va.optString("code", "").takeIf { it.isNotBlank() && it != "null" },
                remainingSeconds = va.optInt("remaining", 0),
                deviceIp = json.optString("device_ip", "unknown"),
                webUrl = va.optString("web_url", "").takeIf { it.startsWith("https://") } ?: DEFAULT_VISUAL_ASTRO_WEB_URL,
            )
        }
    }
}

data class AppSettings(
    val latitude: String,
    val longitude: String,
    val elevationM: String,
    val timezone: String,
    val parkMode: String,
    val parkAlt: String,
    val parkAz: String,
    val minDurationSeconds: String,
    val joystickEnabled: Boolean,
    val debugLogging: Boolean,
    val hardwareSim: Map<String, Boolean>,
    val hardwareComponents: List<String>,
) {
    companion object {
        fun fromJson(json: JSONObject): AppSettings {
            val s = json.optJSONObject("settings") ?: JSONObject()
            val componentsJson = json.optJSONArray("hardware_components")
            val components = buildList {
                for (i in 0 until (componentsJson?.length() ?: 0)) add(componentsJson!!.getString(i))
            }
            val sim = components.associateWith { s.optString("hw_sim_$it", "0") == "1" }
            return AppSettings(
                latitude = s.optString("latitude", ""),
                longitude = s.optString("longitude", ""),
                elevationM = s.optString("elevation_m", ""),
                timezone = s.optString("timezone", "UTC"),
                parkMode = s.optString("park_mode", "zenith"),
                parkAlt = s.optString("park_alt", ""),
                parkAz = s.optString("park_az", ""),
                minDurationSeconds = s.optString("japyscope_min_duration_seconds", ""),
                joystickEnabled = s.optString("joystick_enabled", "0") == "1",
                debugLogging = s.optString("debug_logging", "0") == "1",
                hardwareSim = sim,
                hardwareComponents = components,
            )
        }
    }

    /** The settings to send. With a [baseline], only the fields that differ from it: a save then
     * can't revert something changed elsewhere (the Web UI, say) since the baseline was loaded.
     * The device applies partial updates. */
    fun toJsonPayload(baseline: AppSettings? = null): JSONObject = JSONObject().apply {
        fun <T> field(key: String, value: T, old: T?) { if (baseline == null || value != old) put(key, value) }
        field("latitude", latitude, baseline?.latitude)
        field("longitude", longitude, baseline?.longitude)
        field("elevation_m", elevationM, baseline?.elevationM)
        field("timezone", timezone, baseline?.timezone)
        field("park_mode", parkMode, baseline?.parkMode)
        field("park_alt", parkAlt, baseline?.parkAlt)
        field("park_az", parkAz, baseline?.parkAz)
        field("japyscope_min_duration_seconds", minDurationSeconds, baseline?.minDurationSeconds)
        field("joystick_enabled", joystickEnabled, baseline?.joystickEnabled)
        field("debug_logging", debugLogging, baseline?.debugLogging)
        for (component in hardwareComponents) {
            field("hw_sim_$component", hardwareSim[component] == true, baseline?.let { it.hardwareSim[component] == true })
        }
    }
}

data class SystemState(
    val primarySsid: String,
    val secondarySsid: String,
    val activeSlot: String,
    val mountWifiHost: String,
    val version: String,
) {
    companion object {
        fun fromJson(json: JSONObject) = SystemState(
            primarySsid = json.optString("primary_ssid", ""),
            secondarySsid = json.optString("secondary_ssid", ""),
            activeSlot = json.optString("active_slot", "primary"),
            mountWifiHost = json.optString("mount_wifi_host", ""),
            version = json.optString("version", "unknown"),
        )
    }
}

data class ControlLanguage(val code: String, val label: String)

data class ControlTheme(val key: String, val label: String)

data class ControlsState(
    val language: String,
    val languages: List<ControlLanguage>,
    val theme: String,
    val themes: List<ControlTheme>,
    val sudoPasswordIsDefault: Boolean,
    val customScripts: List<String>,
    val officialScripts: List<String>,
) {
    companion object {
        fun fromJson(json: JSONObject): ControlsState {
            val languages = buildList {
                val array = json.optJSONArrayOrEmpty("languages")
                for (i in 0 until array.length()) {
                    val item = array.getJSONObject(i)
                    add(ControlLanguage(item.getString("code"), item.getString("label")))
                }
            }
            val themes = buildList {
                val array = json.optJSONArrayOrEmpty("themes")
                for (i in 0 until array.length()) {
                    val item = array.getJSONObject(i)
                    add(ControlTheme(item.getString("key"), item.getString("label")))
                }
            }
            fun stringList(key: String) = buildList {
                val array = json.optJSONArrayOrEmpty(key)
                for (i in 0 until array.length()) add(array.getString(i))
            }
            return ControlsState(
                language = json.optString("language", "en"),
                languages = languages,
                theme = json.optString("theme", "arrow"),
                themes = themes,
                sudoPasswordIsDefault = json.optBoolean("sudo_password_is_default", false),
                customScripts = stringList("custom_scripts"),
                officialScripts = stringList("official_scripts"),
            )
        }
    }
}

data class LogEntry(
    val timestamp: String,
    val unit: String,
    val level: String,
    val message: String,
    val raw: String,
) {
    companion object {
        fun fromJson(json: JSONObject) = LogEntry(
            timestamp = json.optString("timestamp", ""),
            unit = json.optString("unit", ""),
            level = json.optString("level", "info"),
            message = json.optString("message", ""),
            raw = json.optString("raw", ""),
        )
    }
}

data class Diagnostics(
    val entries: List<LogEntry>,
    val mailtoUrl: String,
    val issueUrl: String,
) {
    companion object {
        fun fromJson(json: JSONObject): Diagnostics {
            val entriesJson = json.optJSONArray("entries")
            val entries = buildList {
                for (i in 0 until (entriesJson?.length() ?: 0)) add(LogEntry.fromJson(entriesJson!!.getJSONObject(i)))
            }
            return Diagnostics(
                entries = entries,
                mailtoUrl = json.optString("mailto_url", ""),
                issueUrl = json.optString("issue_url", ""),
            )
        }
    }
}

data class FatalAlert(val id: String, val code: String, val detail: String, val issueUrl: String) {
    companion object {
        /** Null when the device reports no undismissed crash. */
        fun fromJson(json: JSONObject): FatalAlert? {
            val fatal = json.optJSONObject("fatal") ?: return null
            return FatalAlert(
                id = fatal.optString("id", ""),
                code = fatal.optString("code", ""),
                detail = fatal.optString("detail", ""),
                issueUrl = fatal.optString("issue_url", ""),
            )
        }
    }
}

data class UpdateStatus(
    val running: Boolean,
    val step: String,
    val phase: String,
    val error: String,
    val aptError: String,
    val result: String,
    val resultAt: String,
) {
    companion object {
        fun fromJson(json: JSONObject) = UpdateStatus(
            running = json.optBoolean("running", false),
            step = json.optString("step", ""),
            phase = json.optString("phase", ""),
            error = json.optString("error", ""),
            aptError = json.optString("apt_error", ""),
            result = json.optString("result", ""),
            resultAt = json.optString("result_at", ""),
        )
    }
}

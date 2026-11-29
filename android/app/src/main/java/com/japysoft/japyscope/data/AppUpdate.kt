package com.japysoft.japyscope.data

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL

data class AppVersion(val versionCode: Int, val versionName: String)

/** The app version the device's release ships (webui `GET /app/version.json`), or null if none/unreachable. */
suspend fun fetchDeviceAppVersion(host: String, port: Int, timeoutMs: Int = 2500): AppVersion? =
    withContext(Dispatchers.IO) {
        var connection: HttpURLConnection? = null
        try {
            connection = (URL("http://$host:$port/app/version.json").openConnection() as HttpURLConnection).apply {
                connectTimeout = timeoutMs
                readTimeout = timeoutMs
                requestMethod = "GET"
            }
            if (connection.responseCode != 200) return@withContext null
            val json = JSONObject(connection.inputStream.bufferedReader().use { it.readText() })
            AppVersion(json.getInt("versionCode"), json.getString("versionName"))
        } catch (e: Exception) {
            null
        } finally {
            connection?.disconnect()
        }
    }

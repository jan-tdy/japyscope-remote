package com.japysoft.japyscope.ui

import android.app.DownloadManager
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.net.Uri
import android.os.Environment
import android.provider.Settings
import android.widget.Toast
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.core.content.ContextCompat
import androidx.core.content.FileProvider
import com.japysoft.japyscope.BuildConfig
import com.japysoft.japyscope.R
import com.japysoft.japyscope.data.AppVersion
import com.japysoft.japyscope.data.fetchDeviceAppVersion
import com.japysoft.japyscope.discovery.JapyDevice
import java.io.File

private const val APK_MIME_TYPE = "application/vnd.android.package-archive"
private const val UPDATE_FILE_NAME = "japyscope-update.apk"

/** "Later" holds for the rest of this process, per offered versionCode. */
private object UpdatePromptSession {
    var dismissedVersionCode = -1
}

@Composable
fun AppUpdatePrompt(device: JapyDevice) {
    // Debug builds carry a different applicationId and signing key, so they can't take the update.
    if (BuildConfig.DEBUG) return
    val context = LocalContext.current
    var offered by remember(device) { mutableStateOf<AppVersion?>(null) }

    LaunchedEffect(device) {
        val available = fetchDeviceAppVersion(device.host, device.port) ?: return@LaunchedEffect
        if (available.versionCode > BuildConfig.VERSION_CODE &&
            available.versionCode != UpdatePromptSession.dismissedVersionCode
        ) {
            offered = available
        }
    }

    val version = offered ?: return
    AlertDialog(
        onDismissRequest = {
            UpdatePromptSession.dismissedVersionCode = version.versionCode
            offered = null
        },
        title = { Text(stringResource(R.string.update_available_title)) },
        text = { Text(stringResource(R.string.update_available_message, version.versionName)) },
        confirmButton = {
            TextButton(onClick = {
                if (!context.packageManager.canRequestPackageInstalls()) {
                    // Dialog stays up: the user grants the permission, comes back and taps Update again.
                    Toast.makeText(context, R.string.update_allow_installs, Toast.LENGTH_LONG).show()
                    context.startActivity(
                        Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:${context.packageName}")),
                    )
                } else {
                    downloadAndInstall(context, "http://${device.host}:${device.port}/app/latest.apk")
                    offered = null
                }
            }) { Text(stringResource(R.string.update_install)) }
        },
        dismissButton = {
            TextButton(onClick = {
                UpdatePromptSession.dismissedVersionCode = version.versionCode
                offered = null
            }) { Text(stringResource(R.string.update_later)) }
        },
    )
}

private fun downloadAndInstall(context: Context, url: String) {
    val appContext = context.applicationContext
    val target = File(appContext.getExternalFilesDir(Environment.DIRECTORY_DOWNLOADS), UPDATE_FILE_NAME)
    target.delete()
    val downloads = appContext.getSystemService(DownloadManager::class.java)
    var downloadId = -1L

    val receiver = object : BroadcastReceiver() {
        override fun onReceive(receiverContext: Context, intent: Intent) {
            if (downloadId == -1L || intent.getLongExtra(DownloadManager.EXTRA_DOWNLOAD_ID, -1) != downloadId) return
            appContext.unregisterReceiver(this)
            if (!downloadSucceeded(downloads, downloadId) || !target.isFile) {
                Toast.makeText(appContext, R.string.update_failed, Toast.LENGTH_LONG).show()
                return
            }
            val apkUri = FileProvider.getUriForFile(appContext, "${appContext.packageName}.fileprovider", target)
            val install = Intent(Intent.ACTION_VIEW)
                .setDataAndType(apkUri, APK_MIME_TYPE)
                .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
            try {
                appContext.startActivity(install)
            } catch (e: Exception) {
                Toast.makeText(appContext, R.string.update_failed, Toast.LENGTH_LONG).show()
            }
        }
    }
    // Registered before enqueue: a fast LAN download can complete before a later registration.
    // The completion broadcast comes from the system downloads provider, another app.
    ContextCompat.registerReceiver(
        appContext, receiver, IntentFilter(DownloadManager.ACTION_DOWNLOAD_COMPLETE), ContextCompat.RECEIVER_EXPORTED,
    )
    downloadId = try {
        downloads.enqueue(
            DownloadManager.Request(Uri.parse(url))
                .setMimeType(APK_MIME_TYPE)
                .setTitle(appContext.getString(R.string.update_downloading))
                .setDestinationUri(Uri.fromFile(target)),
        )
    } catch (e: Exception) {
        appContext.unregisterReceiver(receiver)
        Toast.makeText(appContext, R.string.update_failed, Toast.LENGTH_LONG).show()
        return
    }
    Toast.makeText(appContext, R.string.update_downloading, Toast.LENGTH_SHORT).show()
}

private fun downloadSucceeded(downloads: DownloadManager, downloadId: Long): Boolean =
    downloads.query(DownloadManager.Query().setFilterById(downloadId)).use { cursor ->
        cursor.moveToFirst() &&
            cursor.getInt(cursor.getColumnIndexOrThrow(DownloadManager.COLUMN_STATUS)) == DownloadManager.STATUS_SUCCESSFUL
    }

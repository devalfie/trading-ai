package com.devalfie.tradingai.pairing

import android.content.Context

/**
 * Non-secret facts about this phone's pairing: its device id (for "remove this phone") and the
 * certificate pins from the QR code. The token itself lives in SettingsStore, Keystore-encrypted.
 * Re-pairing overwrites the pins, which is the recovery path if the server's pins ever change.
 */
class PairingStore(context: Context) {
    private val prefs = context.getSharedPreferences("pairing", Context.MODE_PRIVATE)

    fun save(device: PairedDevice) {
        prefs.edit()
            .putString(KEY_ID, device.deviceId)
            .putString(KEY_NAME, device.name)
            .putString(KEY_PINS, device.pins.joinToString(","))
            .apply()
    }

    val deviceId: String? get() = prefs.getString(KEY_ID, null)
    val deviceName: String? get() = prefs.getString(KEY_NAME, null)
    val pins: List<String> get() = PairingLink.parsePins(prefs.getString(KEY_PINS, null).orEmpty())

    fun clear() = prefs.edit().clear().apply()

    private companion object {
        const val KEY_ID = "device_id"
        const val KEY_NAME = "device_name"
        const val KEY_PINS = "pins"
    }
}

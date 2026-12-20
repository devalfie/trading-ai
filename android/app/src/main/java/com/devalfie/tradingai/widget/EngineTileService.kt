package com.devalfie.tradingai.widget

import android.app.PendingIntent
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.os.Build
import android.service.quicksettings.Tile
import android.service.quicksettings.TileService
import com.devalfie.tradingai.MainActivity
import kotlinx.coroutines.runBlocking

/** Quick Settings tile: shows the engine state from the cache. Tapping opens the app; it never acts. */
class EngineTileService : TileService() {

    override fun onStartListening() {
        super.onStartListening()
        val content = runBlocking { TradingWidget.load(this@EngineTileService) }
        qsTile?.apply {
            label = "Trading: ${content.state.label}"
            subtitle = if (content.hidden) "Updated ${content.updated}" else content.pnl
            state = when (content.state) {
                EngineState.Running -> Tile.STATE_ACTIVE
                EngineState.Unknown -> Tile.STATE_UNAVAILABLE
                else -> Tile.STATE_INACTIVE
            }
            contentDescription = content.description
            updateTile()
        }
    }

    override fun onClick() {
        super.onClick()
        val intent = Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            startActivityAndCollapse(PendingIntent.getActivity(this, 0, intent, PendingIntent.FLAG_IMMUTABLE))
        } else {
            @Suppress("DEPRECATION")
            startActivityAndCollapse(intent)
        }
    }

    companion object {
        fun requestUpdate(context: Context) {
            runCatching { requestListeningState(context, ComponentName(context, EngineTileService::class.java)) }
        }
    }
}

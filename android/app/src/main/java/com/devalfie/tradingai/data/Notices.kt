package com.devalfie.tradingai.data

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

/** GET /api/v1/notices: what the owner should know right now, already in plain words. */
@Serializable
data class NoticesDto(
    val notices: List<NoticeDto> = emptyList(),
    @SerialName("real_money") val realMoney: RealMoneyDto? = null,
)

@Serializable
data class NoticeDto(val key: String, val level: String = "warning", val title: String, val detail: String = "")

@Serializable
data class RealMoneyDto(val locked: Boolean, val reasons: List<String> = emptyList())

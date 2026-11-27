/** 发运核对与失败回执 API：只读核对、回执查询、续办、撤下。 */
import { request } from './client'

const API = '/api/shipment'

export type ShipmentReceipt = {
  id: number
  shipment_id: number
  batch_no: string
  status: '待续办' | '已撤下' | '已确认'
  reject_reason: string
  frozen_generation: number
  shipment_status_at_create: string
  created_ts: number
  updated_ts: number
  resolved_reason?: string
}

export type ShipmentPrecheck = {
  ok: boolean
  shipment_id: number
  shipment_status: string | null
  batch_no?: string
  message: string
  frozen_generation: number
}

async function readJson<T>(response: Response): Promise<T> {
  const payload = (await response.json()) as T & { detail?: string }
  if (!response.ok) {
    throw new Error(('detail' in payload && payload.detail) || '发运核对请求失败')
  }
  return payload as T
}

export async function precheckShipment(entryId: number): Promise<ShipmentPrecheck> {
  const response = await request(`${API}/${entryId}/precheck`)
  return readJson<ShipmentPrecheck>(response)
}

export async function listShipmentReceipts(
  shipmentId?: number,
  status?: string,
): Promise<{ ok: boolean; items: ShipmentReceipt[]; total: number }> {
  const params = new URLSearchParams()
  if (shipmentId !== undefined) params.set('shipment_id', String(shipmentId))
  if (status) params.set('status', status)
  const qs = params.toString()
  const response = await request(`${API}/receipts/list${qs ? `?${qs}` : ''}`)
  return readJson(response)
}

export async function resumeShipmentReceipt(
  receiptId: number,
): Promise<{ ok: boolean; message: string; entry: Record<string, any> }> {
  const response = await request(`${API}/receipts/${receiptId}/resume`, { method: 'POST' })
  return readJson(response)
}

export async function withdrawShipmentReceipt(
  receiptId: number,
): Promise<{ ok: boolean; message: string; receipt: ShipmentReceipt }> {
  const response = await request(`${API}/receipts/${receiptId}/withdraw`, { method: 'POST' })
  return readJson(response)
}

import assert from 'node:assert/strict'
import test from 'node:test'
import { yieldAfterBp } from '../src/lib/rfqAssign.ts'

test('positive and negative yield limits round inward at the quote tick', () => {
  assert.equal(yieldAfterBp('2.1449', '-5', 'BUY'), '2.10')
  assert.equal(yieldAfterBp('2.1451', '5', 'SELL'), '2.19')
  assert.equal(yieldAfterBp('-0.0149', '0', 'BUY'), '-0.01')
  assert.equal(yieldAfterBp('-0.0149', '0', 'SELL'), '-0.02')
  assert.equal(yieldAfterBp('2.14', '-5', 'BUY'), '2.09')
})
test('suggested opening retains its nearest-tick convention independently of the limit', () => {
  assert.equal(yieldAfterBp('2.1449', '-5'), '2.09')
  assert.equal(yieldAfterBp('-0.015', '0'), '-0.02')
})

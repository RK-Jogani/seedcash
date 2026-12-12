"""Focused tests for current SeedCash APIs; synthetic data only."""
from pathlib import Path
import pytest
from seedcash.models.psbt_signer import _serialize_keypairs
from seedcash.models.psbt_parser import classify_script
from seedcash.models.psbt_parser import ScriptType
from seedcash.models.psbt_parser import parse_transaction
from seedcash.models.psbt_parser import ParseTransactionResult
from seedcash.models.psbt_parser import Token
from seedcash.models.psbt_parser import Category
from seedcash.models.psbt_parser import TxInput
from seedcash.models.psbt_parser import TxOutput
from seedcash.models.psbt_parser import PSBTParser, resolve_spent_output
from seedcash.models.psbt_signer import BitcoinCashSigner
from seedcash.models.psbt_signer import BCHSignerExpectation
from seedcash.models.psbt_signer import SIGHASH_ALL
from seedcash.models.psbt_signer import SIGHASH_FORKID
from seedcash.models.psbt_signer import SIGHASH_NONE
from seedcash.models.psbt_signer import double_sha256
from seedcash.models.psbt_signer import validate_redeem_script
from seedcash.models.psbt_signer import validate_multisig_redeem_script
from seedcash.models.bip44 import Bip44
from seedcash.models.psbt_signer import ALLOWED_SIGHASH
from seedcash.models.psbt_signer import SIGHASH_ANYONECANPAY
from seedcash.models.psbt_signer import SIGHASH_UTXOS
from seedcash.models.psbt_parser import parse_token_script
import hashlib
import hmac
from types import SimpleNamespace
import ecdsa
from seedcash.models.psbt_parser import parse_psbt
from seedcash.models.psbt_parser import read_varint
from seedcash.models.psbt_signer import parse_bip32_derivation_value
from seedcash.models.psbt_signer import serialize_varint
from seedcash.models.psbt_parser import parse_keypairs
from seedcash.models.tx_constants import CashToken
import json

def audit_integration__varint(n: int) -> bytes:
    if n < 253:
        return bytes([n])
    if n <= 65535:
        return b'\xfd' + n.to_bytes(2, 'little')
    raise ValueError('varint too large for this helper')

def audit_integration__p2pkh_script(h160: bytes=None) -> bytes:
    h160 = h160 or bytes(20)
    return b'v\xa9\x14' + h160 + b'\x88\xac'

def audit_integration__op_return_script(payload: bytes=b'test') -> bytes:
    return b'j' + bytes([len(payload)]) + payload

def audit_integration_build_tx(outputs: list[tuple[int, bytes]], *, input_count: int = 1) -> bytes:
    """
    Minimal legacy BCH tx:
      version(4) | inputs | vout_count | outs... | locktime(4)
    Uses one synthetic input by default for valid transaction parsing.
    """
    body = b'\x01\x00\x00\x00'
    body += audit_integration__varint(input_count)
    for index in range(input_count):
        body += bytes([index + 1]) * 32
        body += b'\x00\x00\x00\x00'  # previous output index
        body += b'\x00'  # empty scriptSig
        body += b'\xff\xff\xff\xff'  # sequence
    body += audit_integration__varint(len(outputs))
    for (value_sats, script) in outputs:
        body += value_sats.to_bytes(8, 'little')
        body += audit_integration__varint(len(script)) + script
    body += b'\x00\x00\x00\x00'
    return body

class TestAuditIntegration:

    class TestTransactionInputOutputCounts:

        def test_transaction_with_no_inputs_is_rejected(self):
            tx = audit_integration_build_tx(
                [(1000, audit_integration__p2pkh_script())], input_count=0,
            )
            with pytest.raises(ValueError, match='at least one input'):
                parse_transaction(tx)

        def test_transaction_with_no_outputs_is_rejected(self):
            tx = audit_integration_build_tx([])
            with pytest.raises(ValueError, match='at least one output'):
                parse_transaction(tx)

        def test_duplicate_input_outpoint_is_rejected(self):
            tx = bytearray(audit_integration_build_tx(
                [(1000, audit_integration__p2pkh_script())], input_count=2,
            ))
            first_input_offset = 5  # 4-byte version plus 1-byte input count
            input_size = 32 + 4 + 1 + 4
            second_input_offset = first_input_offset + input_size
            tx[second_input_offset:second_input_offset + 36] = tx[
                first_input_offset:first_input_offset + 36
            ]

            with pytest.raises(ValueError, match='duplicate input outpoint'):
                parse_transaction(bytes(tx))

    class TestCashTokenGenesisSupply:

        @staticmethod
        def parser_with_genesis_outputs(amounts):
            category = Category(category_id='11' * 32, is_genesis=True, is_ft=True)
            category.outputs = [
                TxOutput(
                    value_satoshis=1000,
                    token=Token(
                        prefix=b'', script_pubkey=b'', category_id=category.category_id,
                        ft_amount=amount,
                    ),
                )
                for amount in amounts
            ]
            parser = PSBTParser.__new__(PSBTParser)
            parser.token_review = SimpleNamespace(ft_categories=[category], nft_categories=[])
            return parser

        def test_genesis_supply_above_bch_money_limit_is_allowed(self):
            supply = 2_100_000_000_000_001
            parser = self.parser_with_genesis_outputs([supply])

            parser.validate_token_tx()

        def test_genesis_supply_at_cash_token_limit_is_allowed(self):
            parser = self.parser_with_genesis_outputs([CashToken.MAX_FT_AMOUNT])

            parser.validate_token_tx()

        def test_genesis_supply_above_cash_token_limit_is_rejected(self):
            parser = self.parser_with_genesis_outputs([CashToken.MAX_FT_AMOUNT, 1])

            with pytest.raises(ValueError, match='too many fungible tokens'):
                parser.validate_token_tx()

    class TestSC02OpReturnFirst:

        def test_parse_op_return_then_p2pkh(self):
            """
        Audit fixture A shape:
          v0 = 8_998_000 OP_RETURN
          v1 = 1_001_000 P2PKH Alice
        Payment list must be Alice only; amount for Alice is 1_001_000.
        """
            alice_h160 = bytes.fromhex('cbdd214121b18cac291e41175e5b9204b9df7457')
            tx = audit_integration_build_tx([(8998000, audit_integration__op_return_script(b'burn')), (1001000, audit_integration__p2pkh_script(alice_h160))])
            result = parse_transaction(tx)
            assert len(result.outputs) == 2
            assert result.outputs[0].script_type == ScriptType.OP_RETURN
            assert result.outputs[0].address is None
            assert result.outputs[0].value_satoshis == 8998000
            assert result.outputs[1].script_type == ScriptType.P2PKH
            assert result.outputs[1].address is not None
            assert result.outputs[1].value_satoshis == 1001000
            payment = [o for o in result.outputs if o.address]
            assert len(payment) == 1
            assert payment[0].value_satoshis == 1001000
            assert payment[0].index == 1

    class TestSC03OnParsedTx:

        def test_unrecognized_bch_locking_script_is_rejected_by_seedcash_policy(self):
            alice = bytes.fromhex('cbdd214121b18cac291e41175e5b9204b9df7457')
            attacker = bytes.fromhex('11' * 20)
            lookalike = b'v\xa9\x14' + alice + b'm' + b'v\xa9\x14' + attacker + b'\x88\xac'
            tx = audit_integration_build_tx([(9000000, lookalike)])
            with pytest.raises(ValueError, match='unknown script type'):
                parse_transaction(tx)

    class TestSC01SighashRuntime:

        def test_none_forkid_not_allowed_constant(self):
            from seedcash.models.psbt_signer import ALLOWED_SIGHASH
            assert SIGHASH_NONE | SIGHASH_FORKID not in ALLOWED_SIGHASH
            assert SIGHASH_ALL | SIGHASH_FORKID in ALLOWED_SIGHASH

        def test_genesis_accepts_tokenized_vout_zero_input(self, monkeypatch):
            category_id = '11' * 32
            spent_category_id = '22' * 32
            prev_txid = bytes.fromhex(category_id)[::-1]
            token = Token(prefix=b'', script_pubkey=audit_integration__p2pkh_script(), category_id=spent_category_id, ft_amount=1)
            spent_output = TxOutput(value_satoshis=1000, index=0, full_script=token.script_pubkey, token=token)
            tx_input = TxInput(prev_txid=prev_txid, prev_index=0, sequence=0)
            parser = PSBTParser.__new__(PSBTParser)
            parser.parsed = {'inputs': [[]]}
            parser.total_input_amount = 0
            parser.total_output_amount = 0
            parser.tx = ParseTransactionResult(version=b'\x01\x00\x00\x00', inputs=[tx_input], outputs=[TxOutput(value_satoshis=900, index=0, full_script=token.script_pubkey, token=Token(prefix=b'', script_pubkey=token.script_pubkey, category_id=category_id, ft_amount=1))], locktime=b'\x00\x00\x00\x00')
            monkeypatch.setattr('seedcash.models.psbt_parser.resolve_spent_output',
                                lambda prev_index, input_pairs, prev_txid=None: spent_output)
            parser.build_token_transaction()
            categories = {cat.category_id: cat for cat in parser.token_review.ft_categories}
            assert categories[category_id].is_genesis
            assert categories[category_id].inputs == []
            assert categories[category_id].outputs == parser.tx.outputs
            assert categories[spent_category_id].inputs == [tx_input]
            assert parser.total_input_amount == 1000

    class TestRedeemScriptValidation:

        def test_standard_multisig_redeem_script_is_accepted(self):
            redeem_script = b'R' + b'!\x02' + bytes(32) + b'!\x03' + bytes(32) + b'R\xae'
            assert validate_multisig_redeem_script(redeem_script) == (redeem_script, [b'\x02' + bytes(32), b'\x03' + bytes(32)])

        @pytest.mark.parametrize('redeem_script', [b'Q', b'Q!' + bytes(33) + b'Q\xae', b'Q ' + bytes(32) + b'Q\xae', b'R!\x02' + bytes(32) + b'Q\xae', b'Q!\x02' + bytes(32) + b'R\xae', b'Q!\x02' + bytes(32) + b'Q\xae\x00'])
        def test_nonstandard_multisig_redeem_script_is_rejected(self, redeem_script):
            with pytest.raises(BCHSignerExpectation, match='redeem script'):
                validate_multisig_redeem_script(redeem_script)

        def test_matching_p2sh20_redeem_script_is_accepted(self):
            redeem_script = b'Q'
            script_pubkey = b'\xa9\x14' + Bip44.hash160(redeem_script) + b'\x87'
            assert validate_redeem_script(script_pubkey, redeem_script) == redeem_script

        def test_mismatched_redeem_script_is_rejected(self):
            redeem_script = b'Q'
            script_pubkey = b'\xa9\x14' + Bip44.hash160(redeem_script) + b'\x87'
            with pytest.raises(BCHSignerExpectation, match='does not match'):
                validate_redeem_script(script_pubkey, b'R')

        def test_matching_p2sh32_redeem_script_is_accepted(self):
            redeem_script = b'Q'
            script_pubkey = b'\xaa ' + double_sha256(redeem_script) + b'\x87'
            assert validate_redeem_script(script_pubkey, redeem_script) == redeem_script

    class TestSC06Units:

        def test_sats_to_bch(self):
            """1 BCH = 1e8 sats. Display must use /1e8, not /1e6."""
            sats = 100000000
            bch = sats / 100000000.0
            wrong = sats / 1000000.0
            assert bch == 1.0
            assert wrong == 100.0

class TestAuditSc01Sc05:

    class TestSC01Sighash:

        def test_allowed_all_forkid(self):
            assert SIGHASH_ALL | SIGHASH_FORKID in ALLOWED_SIGHASH

        def test_allowed_all_forkid_utxos(self):
            assert SIGHASH_ALL | SIGHASH_FORKID | SIGHASH_UTXOS in ALLOWED_SIGHASH

        def test_reject_none_forkid(self):
            """0x42 — post-sign output swap was exploitable."""
            bad = SIGHASH_NONE | SIGHASH_FORKID
            assert bad not in ALLOWED_SIGHASH

        def test_reject_none_acp_forkid(self):
            """0xC2 — same class of unbound outputs."""
            bad = SIGHASH_NONE | SIGHASH_ANYONECANPAY | SIGHASH_FORKID
            assert bad not in ALLOWED_SIGHASH

        def test_reject_without_forkid(self):
            assert SIGHASH_ALL not in ALLOWED_SIGHASH
            assert SIGHASH_NONE not in ALLOWED_SIGHASH

    class TestSC03Lookalike:

        def test_standard_p2pkh_ok(self):
            h160 = bytes.fromhex('cbdd214121b18cac291e41175e5b9204b9df7457')
            script = b'v\xa9\x14' + h160 + b'\x88\xac'
            assert len(script) == 25
            (stype, addr) = classify_script(script)
            assert stype == ScriptType.P2PKH
            assert addr is not None
            assert addr.startswith('bitcoincash:q')

        def test_long_lookalike_rejected(self):
            """startswith/endswith only would accept this; len must be 25."""
            h160 = bytes.fromhex('cbdd214121b18cac291e41175e5b9204b9df7457')
            script = b'v\xa9\x14' + h160 + b'\x88\xac' + b'\x00' * 10
            assert len(script) != 25
            (stype, addr) = classify_script(script)
            assert stype != ScriptType.P2PKH
            assert addr is None

        def test_op2drop_lookalike_rejected(self):
            """
        Audit construction (~49 bytes):
        DUP HASH160 PUSH20(alice) OP_2DROP
        DUP HASH160 PUSH20(attacker) EQUALVERIFY CHECKSIG
        Must NOT display as Alice P2PKH.
        """
            alice = bytes.fromhex('cbdd214121b18cac291e41175e5b9204b9df7457')
            attacker = bytes.fromhex('11' * 20)
            script = b'v\xa9\x14' + alice + b'm' + b'v\xa9\x14' + attacker + b'\x88\xac'
            assert len(script) != 25
            (stype, addr) = classify_script(script)
            assert stype != ScriptType.P2PKH
            assert addr is None

        def test_p2pk_compressed(self):
            script = b'!' + b'\x02' + b'\x11' * 32 + b'\xac'
            assert len(script) == 35
            (stype, addr) = classify_script(script)
            assert stype == ScriptType.P2PK
            assert addr is None

        def test_p2pk_uncompressed(self):
            script = b'A' + b'\x04' + b'\x11' * 64 + b'\xac'
            assert len(script) == 67
            (stype, addr) = classify_script(script)
            assert stype == ScriptType.P2PK
            assert addr is None

        def test_op_return_no_address(self):
            script = b'j\x04test'
            (stype, addr) = classify_script(script)
            assert stype == ScriptType.OP_RETURN
            assert addr is None

        def test_op_return_with_cashtoken_prefix_is_rejected(self):
            category = bytes.fromhex('11' * 32)
            tokenized_op_return = b'\xef' + category + b'\x10\x01' + b'j\x00'
            tx = audit_integration_build_tx([(0, tokenized_op_return)])
            parsed_tx = parse_transaction(tx)
            assert parsed_tx.outputs[0].script_type == ScriptType.OP_RETURN
            assert parsed_tx.outputs[0].token is not None

            parser = PSBTParser.__new__(PSBTParser)
            parser.tx = parsed_tx
            with pytest.raises(ValueError, match='CashTokens on OP_RETURN'):
                parser.validate_op_return_outputs()

    class TestSC02Pairing:

        def test_bch_outputs_only_have_address(self):
            scripts = [b'j\x04dead', b'v\xa9\x14' + bytes(20) + b'\x88\xac']
            addrs = []
            for s in scripts:
                (stype, addr) = classify_script(s)
                if addr:
                    addrs.append(addr)
            assert len(addrs) == 1

        def test_op_return_and_p2pk_filtered(self):
            items = [(ScriptType.OP_RETURN, None), (ScriptType.P2PK, None), (ScriptType.P2PKH, 'bitcoincash:q...')]
            payment = [addr for (st, addr) in items if addr]
            assert len(payment) == 1

    class TestSC04SC05Tokens:

        def test_token_prefix_rejected_reserved_bit(self):
            script = b'\xef' + bytes(32) + b'\x80'
            assert parse_token_script(script) is None

        def test_token_prefix_rejects_invalid_parameters(self):
            category = bytes(32)
            assert parse_token_script(b'\xef' + category + b'\x13') is None
            assert parse_token_script(b'\xef' + category + b'@\x01') is None
            assert parse_token_script(b'\xef' + category + b'`\xfd') is None
            assert parse_token_script(b'\xef' + category + b'\x10\x00') is None
            assert parse_token_script(b'\xef' + category + b'\x10\xfd\x01\x00') is None

        def test_token_prefix_accepts_valid_nft_and_ft(self):
            category = bytes(32)
            nft = b'\xef' + category + b'`\x01x'
            ft = b'\xef' + category + b'\x10\x01'
            assert parse_token_script(nft) is not None
            assert parse_token_script(ft) is not None

        @pytest.mark.parametrize('commitment_size', [128, 129])
        def test_nft_commitment_consensus_length_in_transaction(self, commitment_size):
            prefix = b'\xef' + bytes(32) + b'`' + bytes([commitment_size]) + bytes(commitment_size)
            script = prefix + parser_signing_security_P2PKH
            tx = audit_integration_build_tx([(546, script)])
            if commitment_size == 128:
                parsed = parse_transaction(tx)
                assert len(parsed.outputs[0].token.nft_data.commitment) == 256
            else:
                with pytest.raises(ValueError, match='invalid token prefix'):
                    parse_transaction(tx)

        @pytest.mark.parametrize('commitment_size', [128, 129])
        def test_nft_commitment_consensus_length_in_psbt_output_metadata(self, commitment_size):
            globals_145 = (parser_signing_security_kv(b'\xfb', (145).to_bytes(4, 'little'))
                           + parser_signing_security_kv(b'\x04', b'\x01')
                           + parser_signing_security_kv(b'\x05', b'\x01'))
            token_prefix = b'\xef' + bytes(32) + b'`' + bytes([commitment_size]) + bytes(commitment_size)
            output_field = parser_signing_security_kv(b'6', token_prefix)
            psbt = parser_signing_security_psbt(
                global_extra=globals_145,
                output_map=output_field,
                script=token_prefix + parser_signing_security_P2PKH,
            )
            if commitment_size == 128:
                assert parse_psbt(psbt)['output_count'] == 1
            else:
                with pytest.raises(ValueError, match='invalid token prefix'):
                    parse_psbt(psbt)

        def test_plain_script_not_token(self):
            assert parse_token_script(b'v\xa9\x14' + bytes(20) + b'\x88\xac') is None
parser_signing_security_P2PKH = b'v\xa9\x14' + bytes(20) + b'\x88\xac'

def parser_signing_security_kv(key, value):
    return serialize_varint(len(key)) + key + serialize_varint(len(value)) + value

def parser_signing_security_tx_bytes(script=parser_signing_security_P2PKH):
    return b'\x02\x00\x00\x00\x01' + bytes(32) + bytes(4) + b'\x00' + b'\xff' * 4 + b'\x01' + 900 .to_bytes(8, 'little') + serialize_varint(len(script)) + script + bytes(4)

def parser_signing_security_psbt(global_extra=b'', input_map=b'', output_map=b'', script=parser_signing_security_P2PKH):
    return b'psbt\xff' + parser_signing_security_kv(b'\x00', parser_signing_security_tx_bytes(script)) + global_extra + b'\x00' + input_map + b'\x00' + output_map + b'\x00'

def parser_signing_security_signing_tx(script):
    spent = TxOutput(1000, full_script=script)
    return ParseTransactionResult(b'\x02\x00\x00\x00', [TxInput(bytes(32), 0, 4294967295, spent_output=spent)], [TxOutput(900, full_script=parser_signing_security_P2PKH)], bytes(4))

class TestParserSigningSecurity:

    @staticmethod
    @pytest.mark.parametrize('path', ['m/' + '/'.join(['0'] * 33), 'm/-1', 'm/4294967296', "m/2147483648'", 'm/1//2', 'm/1hh', 'm/+1', 'm/١', 'm/ 1'])
    def test_invalid_paths_rejected_before_derivation(path):
        with pytest.raises(ValueError):
            Bip44.parse_derivation_path(path)

    @staticmethod
    def test_derivation_boundaries():
        assert Bip44.parse_derivation_path("m/2147483647'/4294967295") == [4294967295, 4294967295]
        assert len(Bip44.parse_derivation_path('m/' + '/'.join(['0'] * 32))) == 32
        assert parse_bip32_derivation_value(bytes(132))[1] == [0] * 32
        with pytest.raises(BCHSignerExpectation):
            parse_bip32_derivation_value(bytes(136))

    @staticmethod
    def test_oversized_path_rejected_before_cache_or_crypto():
        signer = BitcoinCashSigner.__new__(BitcoinCashSigner)
        with pytest.raises(BCHSignerExpectation, match='exceeds 32 components'):
            signer._derive_path([0] * 33)

    @staticmethod
    def test_maximum_path_can_use_cached_derivation():
        signer = BitcoinCashSigner.__new__(BitcoinCashSigner)
        path = [0] * 32
        expected = (bytes(32), bytes(33))
        signer._key_cache = {tuple(path): expected}
        assert signer._derive_path(path) == expected

    @staticmethod
    @pytest.mark.parametrize('index', [-1, 4294967296, True, 1.0])
    def test_child_index_rejected_before_crypto(index):
        with pytest.raises(ValueError, match='derivation index'):
            Bip44.derive_child_key(bytes(32), bytes(32), index)

    @staticmethod
    @pytest.mark.parametrize('suffix', [b'', b'\x80', b'\x00', b'@', b'#', b'`\x00', b'`\x81' + bytes(129), b'`\x02\x01', b'\x10\x00', b'\x10\xfd\x01\x00', b'\x10\xff' + (1 << 63).to_bytes(8, 'little')])
    def test_complete_invalid_token_prefix_rejected(suffix):
        try:
            token = parse_token_script(b'\xef' + bytes(32) + suffix)
        except ValueError:
            return
        assert token is None, 'Malformed token prefix was accepted'

    @staticmethod
    def test_valid_token_commitment_and_amount_preserved():
        raw = b'\xef' + bytes(range(32)) + b'q\x02\xab\xcd\xfd\xfd\x00'
        token = parse_token_script(raw + parser_signing_security_P2PKH)
        assert token.prefix == raw
        assert token.script_pubkey == parser_signing_security_P2PKH
        assert token.ft_amount == 253
        assert token.nft_data == Token.NFTData('mutable', 'abcd')

    @staticmethod
    @pytest.mark.parametrize('value', [bytes(8), bytes(8) + b'\x01', bytes(8) + b'\x00\x01', bytes(8) + b'\x01\xef'])
    def test_witness_utxo_invalid_prefix_or_length_rejected(value):
        with pytest.raises(ValueError):
            resolve_spent_output(0, [(b'\x01', value)])

    @staticmethod
    @pytest.mark.parametrize('script', [b'\xef', b'\xef' + bytes(32) + b'\x80', b'\xef' + bytes(32) + b'\x10\x00'])
    def test_witness_utxo_malformed_token_prefix_rejected(script):
        value = bytes(8) + serialize_varint(len(script)) + script
        with pytest.raises(ValueError, match='invalid token prefix'):
            resolve_spent_output(0, [(b'\x01', value)])

    @staticmethod
    def test_valid_witness_utxo_retains_token():
        script = b'\xef' + bytes(32) + b'\x10\x01' + parser_signing_security_P2PKH
        value = 1000 .to_bytes(8, 'little') + serialize_varint(len(script)) + script
        spent = resolve_spent_output(0, [(b'\x01', value)])
        assert spent.value_satoshis == 1000
        assert spent.full_script == script
        assert spent.token.ft_amount == 1

    @staticmethod
    def test_standard_v0_counts_come_from_unsigned_transaction():
        parsed = parse_psbt(parser_signing_security_psbt(global_extra=parser_signing_security_kv(b'\xfb', bytes(4))))
        assert (parsed['psbt_version'], parsed['input_count'], parsed['output_count']) == (0, 1, 1)

    @staticmethod
    @pytest.mark.parametrize('extra', [parser_signing_security_kv(b'\xfb', b'\x02\x00\x00\x00'), parser_signing_security_kv(b'\x04', b'\x01'), parser_signing_security_kv(b'\x00\x01', parser_signing_security_tx_bytes())])
    def test_unsupported_version_and_invalid_global_fields_rejected(extra):
        with pytest.raises(ValueError):
            parse_psbt(parser_signing_security_psbt(global_extra=extra))

    @staticmethod
    @pytest.mark.parametrize('output_map', [parser_signing_security_kv(b'\x03', bytes(8)), parser_signing_security_kv(b'\x04', parser_signing_security_P2PKH), parser_signing_security_kv(b'\x7f', b''), parser_signing_security_kv(b'\x00', b'Q') * 2])
    def test_v0_invalid_output_fields_rejected(output_map):
        with pytest.raises(ValueError):
            parse_psbt(parser_signing_security_psbt(output_map=output_map))

    @staticmethod
    def test_duplicate_unsigned_transaction_rejected():
        with pytest.raises(ValueError, match='duplicate'):
            parse_psbt(parser_signing_security_psbt(global_extra=parser_signing_security_kv(b'\x00', parser_signing_security_tx_bytes())))

    @staticmethod
    def test_parser_boundary_returns_controlled_failure():
        with pytest.raises(TypeError):
            PSBTParser(None)
        with pytest.raises(ValueError):
            PSBTParser(parser_signing_security_psbt())

    @staticmethod
    def test_negative_compactsize_offset_rejected():
        with pytest.raises(ValueError):
            read_varint(b'\x01', -1)

    @staticmethod
    @pytest.mark.parametrize('p2sh32', [False, True])
    def test_matching_redeem_script_produces_independent_bip143_digest(p2sh32):
        signer = BitcoinCashSigner.__new__(BitcoinCashSigner)
        redeem = b'Q'
        locking = (b'\xaa ' + double_sha256(redeem) if p2sh32 else b'\xa9\x14' + Bip44.hash160(redeem)) + b'\x87'
        transaction = parser_signing_security_signing_tx(locking)
        with pytest.raises((ValueError, BCHSignerExpectation)):
            validate_redeem_script(locking, b'R')
        validate_redeem_script(locking, redeem)
        actual = signer.create_sighash(transaction, 0, script_code=redeem)
        preimage = transaction.version + double_sha256(bytes(36)) + double_sha256(b'\xff' * 4) + bytes(36) + b'\x01' + redeem + 1000 .to_bytes(8, 'little') + b'\xff' * 4 + double_sha256(900 .to_bytes(8, 'little') + bytes([len(parser_signing_security_P2PKH)]) + parser_signing_security_P2PKH) + bytes(4) + b'A\x00\x00\x00'
        assert actual == double_sha256(preimage)

    @staticmethod
    @pytest.mark.parametrize('p2sh32', [False, True])
    @pytest.mark.parametrize('tokenized', [False, True])
    def test_p2sh_sighash_requires_redeem_script(p2sh32, tokenized):
        signer = BitcoinCashSigner.__new__(BitcoinCashSigner)
        redeem = b'Q'
        locking = (b'\xaa ' + double_sha256(redeem) if p2sh32 else b'\xa9\x14' + Bip44.hash160(redeem)) + b'\x87'
        transaction = parser_signing_security_signing_tx(locking)
        if tokenized:
            script = b'\xef' + bytes(32) + b'\x10\x01' + locking
            transaction.inputs[0].spent_output.full_script = script
            transaction.inputs[0].spent_output.token = parse_token_script(script)
        with pytest.raises(BCHSignerExpectation, match='requires a redeem script'):
            signer.create_sighash(transaction, 0)

    @staticmethod
    def test_p2pkh_sighash_default_unchanged():
        signer = BitcoinCashSigner.__new__(BitcoinCashSigner)
        transaction = parser_signing_security_signing_tx(parser_signing_security_P2PKH)
        assert signer.create_sighash(transaction, 0) == signer.create_sighash(transaction, 0, script_code=parser_signing_security_P2PKH)

    @staticmethod
    def test_schnorr_bch_challenge_and_quadratic_residue():
        signer = BitcoinCashSigner.__new__(BitcoinCashSigner)
        key = 1 .to_bytes(32, 'big')
        public = Bip44.private_to_public(key)
        message = hashlib.sha256(b'SeedCash synthetic BCH test').digest()
        signature = signer._sign_schnorr(key, message, public)
        assert len(signature) == 64
        r = int.from_bytes(signature[:32], 'big')
        s = int.from_bytes(signature[32:], 'big')
        challenge = int.from_bytes(hashlib.sha256(signature[:32] + public + message).digest(), 'big') % ecdsa.SECP256k1.order
        point = s * ecdsa.SECP256k1.generator + -challenge % ecdsa.SECP256k1.order * ecdsa.VerifyingKey.from_string(public, curve=ecdsa.SECP256k1).pubkey.point
        prime = ecdsa.SECP256k1.curve.p()
        assert point.x() == r
        assert pow(point.y(), (prime - 1) // 2, prime) == 1
        seed = key + message + b'Schnorr+SHA256  '
        (state, value) = (bytes(32), b'\x01' * 32)
        state = hmac.new(state, value + b'\x00' + seed, hashlib.sha256).digest()
        value = hmac.new(state, value, hashlib.sha256).digest()
        state = hmac.new(state, value + b'\x01' + seed, hashlib.sha256).digest()
        value = hmac.new(state, value, hashlib.sha256).digest()
        nonce = int.from_bytes(hmac.new(state, value, hashlib.sha256).digest(), 'big')
        expected_point = nonce * ecdsa.SECP256k1.generator
        if pow(expected_point.y(), (prime - 1) // 2, prime) != 1:
            nonce = ecdsa.SECP256k1.order - nonce
        expected = expected_point.x().to_bytes(32, 'big') + ((nonce + challenge) % ecdsa.SECP256k1.order).to_bytes(32, 'big')
        assert signature == expected

    @staticmethod
    @pytest.mark.parametrize('key,message,public', [(bytes(32), bytes(32), b'\x02' + bytes(32)), (1 .to_bytes(32, 'big'), bytes(31), Bip44.private_to_public(1 .to_bytes(32, 'big'))), (1 .to_bytes(32, 'big'), bytes(32), Bip44.private_to_public(2 .to_bytes(32, 'big')))])
    def test_invalid_schnorr_inputs_rejected(key, message, public):
        with pytest.raises(BCHSignerExpectation):
            BitcoinCashSigner.__new__(BitcoinCashSigner)._sign_schnorr(key, message, public)

    @staticmethod
    def test_v145_output_metadata_must_match_signed_transaction():
        globals_145 = parser_signing_security_kv(b'\xfb', (145).to_bytes(4, 'little')) + parser_signing_security_kv(b'\x04', b'\x01') + parser_signing_security_kv(b'\x05', b'\x01')
        for field in [parser_signing_security_kv(b'\x03', bytes(7)), parser_signing_security_kv(b'\x03', 901 .to_bytes(8, 'little')), parser_signing_security_kv(b'\x04', b'j'), parser_signing_security_kv(b'6', b'\xef' + bytes(32) + b'\x10\x01')]:
            with pytest.raises(ValueError):
                parse_psbt(parser_signing_security_psbt(global_extra=globals_145, output_map=field))

    @staticmethod
    def test_token_unknown_locking_bytecode_fails_closed():
        with pytest.raises(ValueError):
            PSBTParser(parser_signing_security_psbt(script=b'\xef' + bytes(32) + b'\x10\x01Q'))

    @staticmethod
    def test_signer_clears_keys_on_early_failure():
        signer = BitcoinCashSigner.__new__(BitcoinCashSigner)
        signer.private_key = bytes(32)
        signer.chain_code = bytes(32)
        signer._key_cache = {'synthetic': (bytes(32), bytes(33))}
        signer.parser = SimpleNamespace(tx=None)
        with pytest.raises(BCHSignerExpectation, match='No unsigned'):
            signer.signed_psbt()
        assert signer.private_key is None
        assert signer.chain_code is None
        assert signer._key_cache == {}

    @staticmethod
    @pytest.mark.parametrize('witness_value,witness_script', [
        (901, parser_signing_security_P2PKH),
        (900, parser_signing_security_P2PKH + b'\x51'),
    ])
    def test_conflicting_non_witness_and_witness_utxos_rejected(witness_value, witness_script):
        parent = parser_signing_security_tx_bytes()
        txid = double_sha256(parent)
        witness = (witness_value.to_bytes(8, 'little')
                   + serialize_varint(len(witness_script)) + witness_script)
        with pytest.raises(ValueError, match='conflicting'):
            resolve_spent_output(0, [(b'\x00', parent), (b'\x01', witness)], txid)

    @staticmethod
    def test_matching_non_witness_and_witness_utxos_resolve_to_same_output():
        parent = parser_signing_security_tx_bytes()
        txid = double_sha256(parent)
        witness = (900 .to_bytes(8, 'little')
                   + serialize_varint(len(parser_signing_security_P2PKH))
                   + parser_signing_security_P2PKH)

        spent = resolve_spent_output(
            0, [(b'\x00', parent), (b'\x01', witness)], txid
        )

        assert spent.value_satoshis == 900
        assert spent.full_script == parser_signing_security_P2PKH

class TestPsbtParserBoundaries:

    @staticmethod
    def test_non_minimal_compact_size_is_rejected():
        with pytest.raises(ValueError, match='non-minimal'):
            read_varint(b'\xfd\x01\x00', 0)

    @staticmethod
    def test_truncated_compact_size_is_rejected():
        with pytest.raises(ValueError, match='truncated'):
            read_varint(b'\xfe\x01\x00', 0)

    @staticmethod
    def test_duplicate_key_in_map_is_rejected():
        encoded = b'\x01\x01\x00' + b'\x01\x01\x00' + b'\x00'
        with pytest.raises(ValueError, match='duplicate'):
            parse_keypairs(encoded, 0)

    @staticmethod
    def test_repeated_key_type_with_distinct_key_data_is_allowed():
        first_key = b'\x02' + b'\x11' * 33
        second_key = b'\x02' + b'\x22' * 33
        encoded = (
            bytes([len(first_key)]) + first_key + b'\x01a'
            + bytes([len(second_key)]) + second_key + b'\x01b'
            + b'\x00'
        )

        pairs, end = parse_keypairs(encoded, 0)

        assert pairs == [(first_key, b'a'), (second_key, b'b')]
        assert end == len(encoded)

    @staticmethod
    def test_trailing_transaction_bytes_are_rejected():
        transaction = audit_integration_build_tx([(1000, audit_integration__p2pkh_script())])
        with pytest.raises(ValueError, match='trailing'):
            parse_transaction(transaction + b'\x00')

    @staticmethod
    def test_unknown_global_field_is_rejected():
        psbt = b'psbt\xff' + b'\x01\x7f\x00' + b'\x00'
        with pytest.raises(ValueError, match='unknown PSBT global field'):
            parse_psbt(psbt)
psbt_v145_cashtoken_scenarios_FIXTURE_PATH = Path(__file__).with_name('psbtV145CashTokenScenarios.json')

def psbt_v145_cashtoken_scenarios_load_fixture():
    return json.loads(psbt_v145_cashtoken_scenarios_FIXTURE_PATH.read_text())

class TestPsbtV145CashtokenScenarios:

    @staticmethod
    def test_materialized_fixtures_match_declared_transaction_contract():
        fixture = psbt_v145_cashtoken_scenarios_load_fixture()
        assert len(fixture['materializedFixtures']) == fixture['materializedFixtureCount']
        for materialized in fixture['materializedFixtures']:
            for parent in materialized['sourceTransactions']:
                digest = hashlib.sha256(hashlib.sha256(bytes.fromhex(parent['hex'])).digest()).digest()
                assert digest[::-1].hex() == parent['txid']
            if materialized['id'] in ('M06', 'M07'):
                with pytest.raises(ValueError, match='burns'):
                    PSBTParser(bytearray.fromhex(materialized['psbtHex']))
                continue
            parser = PSBTParser(bytearray.fromhex(materialized['psbtHex']))
            assert parser.parsed['unsigned_tx'].hex() == materialized['unsignedTransactionHex']
            assert parser.input_count == len(materialized['inputs'])
            assert parser.output_count == len(materialized['outputs'])
            assert parser.input_amount == sum((int(parent_output['satoshis']) for parent in materialized['sourceTransactions'] for parent_output in parent['outputs'] if any((tx_input['txid'] == parent['txid'] and tx_input['vout'] == parent['outputs'].index(parent_output) for tx_input in materialized['inputs']))))
            assert parser.output_amount == sum((int(output['satoshis']) for output in materialized['outputs']))

    @staticmethod
    @pytest.mark.parametrize('vector', psbt_v145_cashtoken_scenarios_load_fixture()['materializedNegativeVectors'])
    def test_materialized_negative_vectors_are_rejected(vector):
        with pytest.raises(ValueError):
            PSBTParser(bytearray.fromhex(vector['psbtHex']))
sc07_cashaddr_H160 = bytes.fromhex('f5bf48b397dac9') + bytes(13)
sc07_cashaddr_H160 = bytes.fromhex('f5bf48b397dac918a1fe95962deb1a885b7834f9')

class TestSc07Cashaddr:

    class TestSC07CashAddr:

        def test_plain_p2pkh_is_q(self):
            addr = Bip44.hash160_to_cashaddr(sc07_cashaddr_H160, version_byte=0)
            assert ':q' in addr or addr.split(':')[1].startswith('q')

        def test_token_p2pkh_is_z(self):
            addr = Bip44.hash160_to_cashaddr(sc07_cashaddr_H160, version_byte=16)
            assert addr.split(':')[1].startswith('z')

        def test_plain_p2sh20_is_p(self):
            addr = Bip44.hash160_to_cashaddr(sc07_cashaddr_H160, version_byte=8)
            assert addr.split(':')[1].startswith('p')

        def test_token_p2sh_version(self):
            addr = Bip44.hash160_to_cashaddr(sc07_cashaddr_H160, version_byte=24)
            assert addr.split(':')[1].startswith('r')

        def test_classify_token_p2pkh_uses_token_version(self):
            script = b'v\xa9\x14' + sc07_cashaddr_H160 + b'\x88\xac'
            (stype, addr) = classify_script(script, is_token_tx=True)
            assert stype == ScriptType.P2PKH
            assert addr is not None
            assert addr.split(':')[1].startswith('z')

        def test_classify_plain_p2pkh_is_q(self):
            script = b'v\xa9\x14' + sc07_cashaddr_H160 + b'\x88\xac'
            (stype, addr) = classify_script(script, is_token_tx=False)
            assert stype == ScriptType.P2PKH
            assert addr.split(':')[1].startswith('q')

        @pytest.mark.parametrize('tokenized', [False, True])
        def test_classify_p2sh32_requires_hash256(self, tokenized):
            digest = bytes(range(32))
            p2sh32 = b'\xaa\x20' + digest + b'\x87'
            lookalike = b'\xa8\x20' + digest + b'\x87'

            (stype, addr) = classify_script(p2sh32, is_token_tx=tokenized)
            assert stype == ScriptType.P2SH32
            assert addr is not None
            assert addr.split(':')[1].startswith('r' if tokenized else 'p')

            (stype, addr) = classify_script(lookalike, is_token_tx=tokenized)
            assert stype == ScriptType.UNKNOWN
            assert addr is None

        def test_classify_token_prefixed_p2sh32_and_reject_token_lookalike(self):
            category = bytes(range(32))
            bitfield = b'\x10'  # fungible amount follows
            amount = b'\x01'
            digest = bytes(reversed(range(32)))
            p2sh32 = b'\xaa\x20' + digest + b'\x87'
            lookalike = b'\xa8\x20' + digest + b'\x87'

            valid_token = parse_token_script(b'\xef' + category + bitfield + amount + p2sh32)
            invalid_token = parse_token_script(b'\xef' + category + bitfield + amount + lookalike)
            assert valid_token is not None
            assert invalid_token is not None  # prefix valid; locking script classification is separate

            (stype, addr) = classify_script(valid_token.script_pubkey, is_token_tx=True)
            assert stype == ScriptType.P2SH32
            assert addr is not None and addr.split(':')[1].startswith('r')

            (stype, addr) = classify_script(invalid_token.script_pubkey, is_token_tx=True)
            assert stype == ScriptType.UNKNOWN
            assert addr is None


# PSBT global-version encoding is a parser contract, independent of QR transport.
def psbt_version_with_field(value):
    raw = bytes.fromhex(psbt_v145_cashtoken_scenarios_load_fixture()['materializedFixtures'][0]['psbtHex'])
    pairs, end = parse_keypairs(raw, 5)
    pairs = [(key, data) for key, data in pairs if key != b'\xfb']
    pairs.append((b'\xfb', value))
    return b'psbt\xff' + _serialize_keypairs(pairs) + b'\x00' + raw[end:]


def bch_p2pk_signing_psbt(public_key, paytaca_separator=False):
    """Build a BCH v145 PSBT spending a matching synthetic P2PK output."""
    parent_input = (
        bytes(32) + (0xffffffff).to_bytes(4, 'little')
        + b'\x01\x00' + (0xffffffff).to_bytes(4, 'little')
    )


    parent_script = bytes([len(public_key)]) + public_key + b'\xac'
    parent_tx = (
        b'\x02\x00\x00\x00' + b'\x01' + parent_input + b'\x01'
        + (1000).to_bytes(8, 'little') + serialize_varint(len(parent_script))
        + parent_script + bytes(4)
    )
    unsigned_tx = (
        b'\x02\x00\x00\x00' + b'\x01' + double_sha256(parent_tx)
        + bytes(4) + b'\x00' + b'\xff' * 4 + b'\x01'
        + (900).to_bytes(8, 'little')
        + serialize_varint(len(parser_signing_security_P2PKH))
        + parser_signing_security_P2PKH + bytes(4)
    )
    global_pairs = [
        (b'\x00', unsigned_tx),
        (b'\xfb', (145).to_bytes(4, 'little')),
        (b'\x04', b'\x01'),
        (b'\x05', b'\x01'),
    ]
    derivation = bytes(4) + (0).to_bytes(4, 'little')
    input_pairs = [
        (b'\x00', parent_tx),
        (b'\x03', (0x41).to_bytes(4, 'little')),
        (b'\x06' + public_key, derivation),
    ]
    output_pairs = [(b'\x02' + public_key, derivation)]
    return (
        b'psbt\xff' + _serialize_keypairs(global_pairs) + b'\x00'
        + _serialize_keypairs(input_pairs) + b'\x00'
        + (b'\x00' if paytaca_separator else b'')
        + _serialize_keypairs(output_pairs) + b'\x00'
    )


def bch_psbt_with_input_pairs(raw_psbt, input_pairs):
    parsed = parse_psbt(raw_psbt)
    return (
        raw_psbt[:parsed['input_starts']]
        + _serialize_keypairs(input_pairs) + b'\x00'
        + raw_psbt[parsed['input_ends']:]
    )


class TestPsbtVersionEncoding:
    @staticmethod
    @pytest.mark.parametrize('version', [b'', b'\x91', b'\x91\x00', b'\x91\x00\x00', b'\x91\x00\x00\x00\x00', b'\x00\x00\x00\x91', 2 .to_bytes(4, 'little'), 146 .to_bytes(4, 'little')])
    def test_bad_version_rejected(version):
        with pytest.raises(ValueError):
            parse_psbt(psbt_version_with_field(version))

    @staticmethod
    def test_version145_is_exact_uint32_little_endian():
        parsed = parse_psbt(psbt_version_with_field(b'\x91\x00\x00\x00'))
        assert parsed['psbt_version'] == 145


class TestSignerInputEligibility:

    @staticmethod
    def signer_for(psbt, private_key, public_key, monkeypatch):
        parser = PSBTParser(psbt)
        signer = BitcoinCashSigner.__new__(BitcoinCashSigner)
        signer.parser = parser
        signer.private_key = private_key
        signer.chain_code = bytes(32)
        signer._key_cache = {}
        monkeypatch.setattr(signer, 'find_derivation_path', lambda pairs: [0])
        monkeypatch.setattr(signer, '_derive_path', lambda path: (private_key, public_key))
        return signer

    def test_already_signed_input_does_not_claim_new_signature_added(self, monkeypatch):
        private_key = (1).to_bytes(32, 'big')
        public_key = Bip44.private_to_public(private_key)
        raw = bch_p2pk_signing_psbt(public_key)
        parsed = parse_psbt(raw)
        input_pairs = parsed['inputs'][0] + [(b'\x02' + public_key, b'\x01' * 65)]
        psbt = bch_psbt_with_input_pairs(raw, input_pairs)
        signer = self.signer_for(psbt, private_key, public_key, monkeypatch)

        with pytest.raises(BCHSignerExpectation, match='any inputs that can be signed'):
            signer.signed_psbt()
        assert signer.private_key is None

    def test_input_without_wallet_derivation_is_not_signed(self, monkeypatch):
        private_key = (1).to_bytes(32, 'big')
        public_key = Bip44.private_to_public(private_key)
        raw = bch_p2pk_signing_psbt(public_key)
        parsed = parse_psbt(raw)
        input_pairs = [pair for pair in parsed['inputs'][0] if pair[0][0] != 0x06]
        psbt = bch_psbt_with_input_pairs(raw, input_pairs)
        signer = self.signer_for(psbt, private_key, public_key, monkeypatch)
        monkeypatch.setattr(signer, 'find_derivation_path', lambda pairs: None)

        with pytest.raises(BCHSignerExpectation, match='any inputs that can be signed'):
            signer.signed_psbt()
        assert signer.private_key is None

class TestPsbtLoadingWorkflow:
    @staticmethod
    @pytest.mark.parametrize('invalid', [False, True])
    def test_parse_in_run_routes_and_stops_loading(monkeypatch, invalid):
        from seedcash.views import psbt_views
        from seedcash.views.view import View
        from seedcash.gui.screens import screen

        controller = SimpleNamespace(psbt_bytes=b'synthetic-psbt', psbt_parser=object())
        calls = []
        parser = SimpleNamespace(token_review=None)

        def parse(raw):
            assert raw == controller.psbt_bytes
            assert controller.psbt_parser is None
            calls.append('parse')
            if invalid:
                raise ValueError('synthetic-sensitive-error')
            return parser

        class LoadingScreen:
            def __init__(self, **kwargs):
                pass

            def start(self):
                calls.append('start')

            def stop(self):
                calls.append('stop')

        monkeypatch.setattr(View, '__init__', lambda self: setattr(self, 'controller', controller))
        monkeypatch.setattr(screen, 'LoadingScreenThread', LoadingScreen)
        monkeypatch.setattr(psbt_views, 'PSBTParser', parse)
        monkeypatch.setattr(psbt_views.time, 'sleep', lambda seconds: None)
        view = psbt_views.LoadingPSBTView()
        assert calls == ['start']
        destination = view.run()
        assert calls == ['start', 'parse', 'stop']
        assert destination.View_cls is (psbt_views.PSBTParsingErrorView if invalid else psbt_views.BCHPSBTOverviewView)
        assert destination.skip_current_view
        assert 'synthetic-sensitive-error' not in repr(destination)
        assert controller.psbt_parser is (None if invalid else parser)

class TestPaytaca145Framing:
    @staticmethod
    @pytest.mark.parametrize('item', psbt_v145_cashtoken_scenarios_load_fixture()['materializedFixtures'], ids=lambda item: item['id'])
    def test_extra_separator_preserved_when_rebuilding_inputs(item):
        raw = bytes.fromhex(item['psbtHex'])
        ordinary = parse_psbt(raw)
        boundary = ordinary['input_ends']
        paytaca = raw[:boundary] + b'\x00' + raw[boundary:]
        parsed = parse_psbt(paytaca)
        assert parsed['inputs'] == ordinary['inputs']
        assert parsed['outputs'] == ordinary['outputs']
        assert parsed['input_ends'] == boundary
        if item['id'] in ('M06', 'M07'):
            with pytest.raises(ValueError, match='burns'):
                PSBTParser(paytaca)
        else:
            PSBTParser(paytaca)
        # Exercise the signer's reconstruction boundary with a new partial sig.
        maps = [list(pairs) for pairs in parsed['inputs']]
        maps[0].append((b'\x02' + Bip44.private_to_public((1).to_bytes(32, 'big')), bytes(64) + b'\x41'))
        rebuilt = paytaca[:parsed['input_starts']]
        rebuilt += b''.join(_serialize_keypairs(pairs) + b'\x00' for pairs in maps)
        rebuilt += paytaca[parsed['input_ends']:]
        reparsed = parse_psbt(rebuilt)
        assert reparsed['inputs'] == maps
        assert reparsed['outputs'] == parsed['outputs']
        assert rebuilt[reparsed['input_ends']] == 0

    @staticmethod
    @pytest.mark.parametrize('suffix', [b'\x00', b'\x01'])
    def test_trailing_bytes_still_rejected(suffix):
        raw = psbt_version_with_field((145).to_bytes(4, 'little'))
        boundary = parse_psbt(raw)['input_ends']
        with pytest.raises(ValueError):
            parse_psbt(raw[:boundary] + b'\x00' + raw[boundary:] + suffix)

    @staticmethod
    def test_repeated_extra_separators_rejected():
        raw = psbt_version_with_field((145).to_bytes(4, 'little'))
        boundary = parse_psbt(raw)['input_ends']
        with pytest.raises(ValueError):
            parse_psbt(raw[:boundary] + b'\x00\x00' + raw[boundary:])

    @staticmethod
    @pytest.mark.parametrize('paytaca_separator', [False, True])
    def test_signed_psbt_preserves_output_suffix(monkeypatch, paytaca_separator):
        private_key = (1).to_bytes(32, 'big')
        public = Bip44.private_to_public(private_key)
        raw = bch_p2pk_signing_psbt(public, paytaca_separator)
        parser = PSBTParser(raw)
        original_outputs = list(parser.parsed['outputs'])
        original_suffix = raw[parser.parsed['input_ends']:]
        signer = BitcoinCashSigner.__new__(BitcoinCashSigner)
        signer.parser = parser
        signer.private_key = private_key
        signer.chain_code = bytes(32)
        signer._key_cache = {}
        # Pin derivation to the known test key; keep BCH UTXO ownership real.
        monkeypatch.setattr(signer, 'find_derivation_path', lambda pairs: [0])
        monkeypatch.setattr(signer, '_derive_path', lambda path: ((1).to_bytes(32, 'big'), public))
        signed = signer.signed_psbt()
        parsed = parse_psbt(signed)
        assert parsed['outputs'] == original_outputs
        assert bytes(signed[parsed['input_ends']:]) == original_suffix
        assert any(key == b'\x02' + public and len(value) == 65 for key, value in parsed['inputs'][0])
        assert signer.private_key is None

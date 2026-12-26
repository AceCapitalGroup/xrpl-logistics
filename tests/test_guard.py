"""
Offline tests for the network guard in net.py: the code runs on testnet and
devnet, and nowhere else. No network: every request is answered here.

    python -m unittest discover -s tests
"""
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xrpl.clients import JsonRpcClient  # noqa: E402
from xrpl.models.requests import AccountInfo, ServerInfo  # noqa: E402
from xrpl.models.transactions import AccountSet, Batch, Payment  # noqa: E402
from xrpl.models.transactions.batch import BatchFlag  # noqa: E402
from xrpl.wallet import Wallet  # noqa: E402

from xrpl_logistics import identity, net, payee  # noqa: E402

WALLET, OTHER = Wallet.create(), Wallet.create()
ROOT = "ab" * 32
ELSEWHERE = ("https://xrplcluster.com", "https://s1.ripple.com:51234",
             "http://localhost:5005", net.NETWORKS["testnet"]["url"] + "/",
             "https://s.altnet.rippletest.net.example.invalid:51234", "")


class ServerCase(unittest.TestCase):
    """Every request goes to `self.info`, and is kept in `self.asked`."""

    def setUp(self):
        self.info, self.asked = {}, []

        def request(client, request):
            self.asked.append((client.url, request))
            return SimpleNamespace(result={"info": self.info}, is_successful=lambda: True)

        patch = mock.patch.object(JsonRpcClient, "request", request)
        patch.start()
        self.addCleanup(patch.stop)


class ConnectTest(ServerCase):

    def test_testnet_and_devnet_are_let_in(self):
        for name, network_id in (("testnet", 1), ("devnet", 2)):
            with self.subTest(name):
                self.info, self.asked = {"network_id": network_id}, []
                client = net.connect(name)
                self.assertEqual(net.network_of(client), name)
                (url, request), = self.asked            # the server itself was asked
                self.assertEqual(url, net.NETWORKS[name]["url"])
                self.assertIsInstance(request, ServerInfo)

    def test_testnet_is_what_you_get_without_a_name(self):
        self.info = {"network_id": 1}
        self.assertEqual(net.network_of(net.connect()), "testnet")

    def test_another_name_is_refused_before_anything_is_asked(self):
        for name in ("mainnet", "main", "Testnet", "testnet ", "", None, ELSEWHERE[0]):
            with self.subTest(name), self.assertRaisesRegex(SystemExit, "is not allowed"):
                net.connect(name)
        self.assertEqual(self.asked, [])

    def test_a_server_that_reports_another_network_is_refused(self):
        # 0 is the main network. A server of that one may also leave the field out.
        for info in ({"network_id": 0}, {}, {"network_id": None}, {"network_id": 21337},
                     {"network_id": "1"}):
            self.info = info
            for name in ("testnet", "devnet"):
                with self.subTest(info, name=name), self.assertRaisesRegex(
                        SystemExit, f"network_id is {info.get('network_id')!r}, not {name}"):
                    net.connect(name)

    def test_the_two_test_networks_are_not_mixed_up(self):
        self.info = {"network_id": 2}
        with self.assertRaisesRegex(SystemExit, "network_id is 2, not testnet"):
            net.connect("testnet")
        self.info = {"network_id": 1}
        with self.assertRaisesRegex(SystemExit, "network_id is 1, not devnet"):
            net.connect("devnet")

    def test_only_the_two_test_networks_are_on_the_list(self):
        self.assertEqual({name: network["network_id"] for name, network in net.NETWORKS.items()},
                         {"testnet": 1, "devnet": 2})
        for network in net.NETWORKS.values():
            self.assertIn(".rippletest.net:", network["url"])


class OwnServerTest(ServerCase):
    """connect_own(): checks through a server on this machine, and nothing else."""

    URL = "http://localhost:5005"

    def own(self, network_id=1, network="testnet", url=URL):
        self.info = {"network_id": network_id}
        return net.connect_own(url, network)

    def test_a_test_network_server_on_this_machine_is_let_in(self):
        for url in (self.URL, "http://127.0.0.1:51234/", "http://[::1]:5005"):
            for network_id, network in ((1, "testnet"), (2, "devnet")):
                with self.subTest(url, network=network):
                    self.assertEqual(net.network_of(self.own(network_id, network, url)), network)

    def test_any_other_address_is_refused_before_anything_is_asked(self):
        for url in ("https://xrplcluster.com", "https://s1.ripple.com:51234",
                    "http://localhost.example.invalid:5005",
                    "http://localhost:5005@example.invalid",
                    "http://example.invalid:80/http://localhost:5005", "http://localhost",
                    "http://localhost:5005\n", "http://user@localhost:5005", "", None):
            with self.subTest(url), self.assertRaisesRegex(SystemExit, "not a server on this"):
                self.own(url=url)
        with self.assertRaisesRegex(SystemExit, "is not allowed"):
            self.own(network="mainnet")
        self.assertEqual(self.asked, [])

    def test_a_main_network_server_is_refused(self):
        for network_id in (0, None, 2, 21337):
            with self.subTest(network_id), self.assertRaisesRegex(SystemExit, "not testnet"):
                self.own(network_id)

    def test_one_made_without_asking_the_server_is_refused(self):
        with self.assertRaisesRegex(SystemExit, "not on testnet or devnet"):
            net.network_of(net._OwnServer(self.URL))

    def test_it_reads(self):
        client = self.own()
        net.ask(client, AccountInfo(account=WALLET.address))
        self.assertEqual(self.asked[-1][0], self.URL)

    def test_it_does_not_send(self):
        client = self.own()
        tx = AccountSet(account=WALLET.address, sequence=5, fee="10", last_ledger_sequence=99)
        with mock.patch.object(net, "generate_faucet_wallet") as funded:
            for call in (lambda: net.send(client, tx, WALLET),
                         lambda: net.expect_refusal(client, tx, WALLET),
                         lambda: net.make_wallets(client, 1)):
                with self.assertRaisesRegex(SystemExit, "for checks only"):
                    call()
        funded.assert_not_called()
        self.assertEqual(len(self.asked), 1)            # connect_own() itself, and no more


class OwnServerRequestTest(unittest.TestCase):

    def test_a_submit_is_stopped_below_every_helper(self):
        # xrpl-py's own functions, handed the client directly. Nothing is patched but the wire.
        client = net._OwnServer("http://localhost:5005")
        signed = net.sign(AccountSet(account=WALLET.address, sequence=5, fee="10",
                                     last_ledger_sequence=99), WALLET)
        with mock.patch("xrpl.asyncio.clients.json_rpc_base.AsyncClient") as wire, \
                self.assertRaisesRegex(SystemExit, "submit is not a read"):
            net.submit(signed, client)
        wire.assert_not_called()


class ClientTest(ServerCase):
    """A client somebody made without connect()."""

    def refused(self, call):
        for url in ELSEWHERE:
            with self.subTest(url), self.assertRaisesRegex(SystemExit, "not on testnet or devnet"):
                call(JsonRpcClient(url))
        self.assertEqual(self.asked, [])

    def test_network_of(self):
        self.refused(net.network_of)

    def test_nothing_is_read_through_it(self):
        self.refused(lambda client: net.ask(client, AccountInfo(account=WALLET.address)))
        self.refused(net.ledger_time)
        self.refused(lambda client: net.fetch_tx(client, "AB" * 32))

    def test_nothing_is_sent_through_it(self):
        tx = AccountSet(account=WALLET.address)
        ready = net.sign(AccountSet(account=WALLET.address, sequence=5, fee="10",
                                    last_ledger_sequence=99), WALLET)
        batch = Batch(account=WALLET.address, flags=BatchFlag.TF_ALL_OR_NOTHING,
                      raw_transactions=[tx, AccountSet(account=OTHER.address)])
        shown = Payment(account=WALLET.address, destination=OTHER.address, amount="1",
                        credential_ids=["AB" * 32])
        with mock.patch.object(net, "submit") as submitted, \
                mock.patch.object(net, "autofill_and_sign") as signed, \
                mock.patch.object(net, "autofill") as filled, \
                mock.patch.object(identity, "autofill") as filled_too, \
                mock.patch.object(net, "generate_faucet_wallet") as funded:
            for call in (lambda client: net.send(client, tx, WALLET),
                         lambda client: net.send(client, ready),
                         lambda client: net.expect_refusal(client, tx, WALLET),
                         lambda client: net.expect_refusal(client, ready),
                         lambda client: net.fill_batch(client, batch, 1),
                         lambda client: net.sign_with_credentials(client, shown, WALLET),
                         lambda client: net.make_wallets(client, 1),
                         lambda client: identity.pay_with_credentials(
                             client, WALLET, OTHER.address, 1, ["AB" * 32])):
                self.refused(call)
        for stand_in in (submitted, signed, filled, filled_too, funded):
            stand_in.assert_not_called()

    def test_no_lock_is_opened_or_proposed_through_it(self):
        keys = [Wallet.create().address for _ in range(3)]
        self.refused(lambda client: payee.open_lock(client, WALLET, keys, ROOT))
        self.refused(lambda client: payee.propose_change(client, WALLET.address, ROOT))
        self.refused(lambda client: payee.propose_swap(client, WALLET.address, ROOT))


if __name__ == "__main__":
    unittest.main()

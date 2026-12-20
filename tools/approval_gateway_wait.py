"""``tools.approval_gateway_wait`` moved to ``approval.gateway_wait``.

Fork-only alias for the old name. Product code imports ``approval.gateway_wait``; the only importers
left are the public fleet repo's native Linear seam tests. Delete this file once they import the
new name.
"""
import sys

from approval import gateway_wait

sys.modules[__name__] = gateway_wait

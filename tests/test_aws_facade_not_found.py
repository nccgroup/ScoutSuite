import asyncio
import unittest
from unittest import mock

from asyncio_throttle import Throttler
from botocore.exceptions import ClientError

from ScoutSuite.providers.aws.facade.sns import SNSFacade
from ScoutSuite.providers.aws.facade.sqs import SQSFacade


def _run(coroutine):
    loop = asyncio.new_event_loop()
    loop.throttler = Throttler(rate_limit=999999, period=1)
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(coroutine)
    finally:
        loop.close()


def _client_error(code, operation):
    return ClientError({'Error': {'Code': code, 'Message': 'gone'}}, operation)


class TestNotFoundHandlers(unittest.TestCase):
    """Resources deleted during a scan must produce a warning, not a TypeError."""

    def test_sns_topic_not_found_is_a_warning(self):
        client = mock.Mock()
        client.get_topic_attributes.side_effect = _client_error('NotFound', 'GetTopicAttributes')
        topic = {'TopicArn': 'arn:aws:sns:us-east-1:111111111111:gone'}
        with mock.patch('ScoutSuite.providers.aws.facade.sns.AWSFacadeUtils.get_client', return_value=client), \
                mock.patch('ScoutSuite.providers.aws.facade.sns.print_warning') as warning, \
                mock.patch('ScoutSuite.providers.aws.facade.sns.print_exception') as exception:
            _run(SNSFacade()._get_and_set_topic_attributes(topic, 'us-east-1'))
        warning.assert_called_once()
        exception.assert_not_called()

    def test_sqs_queue_not_found_is_skipped(self):
        client = mock.Mock()
        client.list_queues.return_value = {'QueueUrls': ['https://sqs/gone', 'https://sqs/ok']}

        def get_queue_attributes(QueueUrl, AttributeNames):
            if QueueUrl.endswith('gone'):
                raise _client_error('AWS.SimpleQueueService.NonExistentQueue', 'GetQueueAttributes')
            return {'Attributes': {'QueueArn': 'arn:aws:sqs:us-east-1:111111111111:ok'}}

        client.get_queue_attributes.side_effect = get_queue_attributes
        with mock.patch('ScoutSuite.providers.aws.facade.sqs.AWSFacadeUtils.get_client', return_value=client), \
                mock.patch('ScoutSuite.providers.aws.facade.sqs.print_warning') as warning, \
                mock.patch('ScoutSuite.providers.aws.facade.sqs.print_exception') as exception:
            queues = _run(SQSFacade().get_queues('us-east-1', ['QueueArn']))
        self.assertEqual(queues, [('https://sqs/ok', {'QueueArn': 'arn:aws:sqs:us-east-1:111111111111:ok'})])
        warning.assert_called_once()
        exception.assert_not_called()

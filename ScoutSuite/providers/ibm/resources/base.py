"""This module provides implementations for Resources and CompositeResources for IBM Cloud."""

import abc
import inspect

from ScoutSuite.providers.base.resources.base import Resources, CompositeResources


class IBMResources(Resources, metaclass=abc.ABCMeta):
    """This is the base class for IBM Cloud resources.

    Region arguments (e.g. 'regions' and 'excluded_regions') are passed to the fetch of every service, including
    global ones such as IAM. For that reason, 'fetch_all' must accept '**kwargs' in every subclass: a subclass that
    does not is rejected when the class is defined.
    """

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        if 'fetch_all' in cls.__dict__:
            parameters = inspect.signature(cls.fetch_all).parameters.values()
            if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters):
                raise TypeError(f"{cls.__name__}.fetch_all must accept **kwargs")


class IBMCompositeResources(IBMResources, CompositeResources, metaclass=abc.ABCMeta):
    """This class represents a collection of composite Resources (resources that include nested resources referred as
    their children). Classes extending IBMCompositeResources have to define a '_children' attribute which consists of
    a list of tuples describing the children. The tuples are expected to respect the following format:
    (<child_class>, <child_name>). 'child_name' is used to indicate the name under which the child resources will be
    stored in the parent object.
    """

    pass

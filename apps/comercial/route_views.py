import json
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import render, get_object_or_404
from django.views.decorators.http import require_GET, require_POST
from django.views.generic import TemplateView

from apps.users.models import Subsidiary
from apps.users.user_helpers import get_subsidiary_by_user
from .models import Route, RouteStop


class RouteListView(TemplateView):
    template_name = 'comercial/route_list.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        subsidiary = get_subsidiary_by_user(self.request.user)
        routes = list(
            Route.objects.filter(origin=subsidiary, is_active=True)
            .prefetch_related('stops')
            .select_related('origin', 'destination')
        )
        ctx['routes'] = routes
        ctx['subsidiary'] = subsidiary
        ctx['subsidiaries'] = Subsidiary.objects.filter(is_enabled=True).order_by('name')

        # Datos seguros para el JS (evita inyección desde data-* con caracteres especiales)
        routes_json = {}
        stops_json = {}
        for r in routes:
            routes_json[str(r.pk)] = {
                'destination_id': r.destination_id,
                'name': r.name or '',
                'price': float(r.default_price),
            }
            for s in r.stops.all():
                stops_json[str(s.pk)] = {
                    'route_id': r.pk,
                    'name': s.name,
                    'price': float(s.default_price),
                }
        ctx['routes_json'] = json.dumps(routes_json)
        ctx['stops_json'] = json.dumps(stops_json)
        return ctx


@require_POST
@login_required
def route_save(request):
    """Crear o editar una ruta."""
    try:
        data = json.loads(request.body)
        route_id = data.get('route_id')
        subsidiary = get_subsidiary_by_user(request.user)
        dest_id = int(data['destination_id'])
        destination = Subsidiary.objects.get(pk=dest_id, is_enabled=True)
        if destination == subsidiary:
            return JsonResponse({'success': False, 'message': 'El destino no puede ser la misma sede de origen.'})
        name = (data.get('name') or '').strip()
        default_price = data.get('default_price', 0)
        if route_id:
            route = get_object_or_404(Route, pk=route_id, origin=subsidiary)
            route.destination = destination
            route.name = name
            route.default_price = default_price
            route.save()
        else:
            if Route.objects.filter(origin=subsidiary, destination=destination).exists():
                return JsonResponse({'success': False, 'message': 'Ya existe una ruta desde esta sede a ese destino.'})
            route = Route.objects.create(
                origin=subsidiary,
                destination=destination,
                name=name,
                default_price=default_price,
            )
        return JsonResponse({'success': True, 'route_id': route.pk, 'message': 'Ruta guardada.'})
    except (KeyError, ValueError, Subsidiary.DoesNotExist) as e:
        return JsonResponse({'success': False, 'message': str(e)})


@require_POST
@login_required
def route_toggle(request, pk):
    subsidiary = get_subsidiary_by_user(request.user)
    route = get_object_or_404(Route, pk=pk, origin=subsidiary)
    route.is_active = not route.is_active
    route.save(update_fields=['is_active'])
    return JsonResponse({'success': True, 'is_active': route.is_active})


@require_POST
@login_required
def stop_save(request):
    """Crear o editar una parada dentro de una ruta."""
    try:
        data = json.loads(request.body)
        stop_id = data.get('stop_id')
        route_id = int(data['route_id'])
        subsidiary_user = get_subsidiary_by_user(request.user)
        route = get_object_or_404(Route, pk=route_id, origin=subsidiary_user)
        name = (data.get('name') or '').strip()
        if not name:
            return JsonResponse({'success': False, 'message': 'El nombre de la parada es obligatorio.'})
        default_price = data.get('default_price', 0)
        if stop_id:
            stop = get_object_or_404(RouteStop, pk=stop_id, route=route)
            stop.name = name
            stop.default_price = default_price
            stop.save()
        else:
            stop = RouteStop.objects.create(
                route=route, name=name, default_price=default_price,
            )
        return JsonResponse({'success': True, 'stop_id': stop.pk, 'message': 'Parada guardada.'})
    except (KeyError, ValueError) as e:
        return JsonResponse({'success': False, 'message': str(e)})


@require_POST
@login_required
def stop_delete(request, pk):
    subsidiary_user = get_subsidiary_by_user(request.user)
    stop = get_object_or_404(RouteStop, pk=pk, route__origin=subsidiary_user)
    stop.delete()
    return JsonResponse({'success': True})


@require_GET
@login_required
def route_stops_json(request, pk):
    """Devuelve las paradas de una ruta + el destino final, para poblar el combo de destino en emisión."""
    route = get_object_or_404(Route, pk=pk)
    stops = list(route.stops.filter(is_active=True).order_by('name'))
    items = [{'id': s.pk, 'name': s.name, 'price': float(s.default_price)} for s in stops]
    items.append({
        'id': route.destination_id,
        'name': route.destination.name,
        'price': float(route.default_price),
        'is_final': True,
    })
    return JsonResponse({'success': True, 'stops': items, 'route_name': route.display_name()})


@require_GET
@login_required
def routes_for_subsidiary(request):
    """Rutas disponibles desde la sede actual del usuario (para el formulario de programación)."""
    subsidiary = get_subsidiary_by_user(request.user)
    routes = Route.objects.filter(
        origin=subsidiary, is_active=True
    ).select_related('destination').order_by('destination__name')
    return JsonResponse({
        'success': True,
        'routes': [{'id': r.pk, 'name': r.display_name()} for r in routes],
    })
